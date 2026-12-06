"""
coordinator_core.workday_complete.apply — the `workday-complete` computed-
skill engine's MUTATING half, standalone-conformant per coordinator-content-repo
`coordinator/docs/wiki/computed-skills.md` § The compute/apply split and
§ What bounds a mutating apply half.

Purpose: recomputes `brief.brief()` in-process (never trusts a caller-
supplied decision object), applies the HALT CONTRACT (per-directive,
disposition-value-aware — see `_execute_directives` below), and executes
every execution-ready `directives[]` entry through a CLOSED, literal
dispatch table naming the C1 consumes-manifest CLIs. `apply()`'s own
`for_date`/`only_mode` kwargs (mirroring `brief.brief()`'s same-named
kwargs byte-for-byte — see that function's docstring) are threaded
straight into the recompute call so a targeted `--for-date <d> --only`
ceremony run date-scopes `d_step3_5_backfill_phase_b` in the MUTATING half
too, not only the compute half brief() already covered
(`f1ced234febc8e2e09ebe8e7f3f75cdac7151300`) — without this, the recompute
here silently rebuilt the directive with neither flag and Phase B wrapped
every gap row regardless of what the ceremony run asked for. Deliberately does NOT
build or depend on `coordinator_core.contract.apply_base` (the D1 shared
mutating-apply runner) — that module is a different baton's anti-scope
surface (plan § Anti-scope); this module's directive-execution engine,
closed dispatch, and halt contract are authored locally instead (plan §
Tasks C2 body, "Apply half (the Staff Engineer F1)" paragraph).

Contract (frozen, reviewed): coordinator-content-repo coordinator/docs/wiki/computed-skills.md
Spec backlink: coordinator-content-repo:pln-b1-ceremony-complete-computed--9ffa54, chunk C2

HALT CONTRACT (2026-07-24 premise-check reconciliation; mirrors the pickup
exemplar's AC10 design, `agent-klabauter/docs/plans/2026-07-24-pickup-as-a-
fully-assembled-decision-sur.md`, the Director of Engineering v2 finding 1): a directive `d` gated
on judgment_point `j` (`d["depends_on"] == j["id"]`) is resolved-to-fire iff
`decisions[j_id]["disposition"]` is set AND that CHOSEN disposition's own
`resolves` list (looked up in `j["dispositions"]`) includes `d["id"]` —
never merely "some disposition was picked." A directive whose `depends_on`
is `None` always fires, regardless of any OTHER judgment point's resolution
state — this is what makes a mechanical directive (e.g. the improvement-
queue nudge) immune to an unrelated open ambiguous-dirty-tree ask blocking
it. This halts THAT ONE directive, never the whole run.

Security-load-bearing (mirrors `pickup_assemble.apply`'s own the Director of Engineering F1 /
The Staff Engineer second-pass finding #1 shape): the executable universe this module
can reach is a CLOSED CONSTRUCTION. `directives[].cli` resolves through
`_CLI_DISPATCH` — a literal, hardcoded `dict[str, Path]` naming exactly the
C1 consumes-manifest — never `getattr`, never `importlib.import_module` on
a brief-derived string, never a subprocess/shell invocation built from
`directives[].args`. Every named script is loaded ONCE, by a fixed literal
path resolved from THIS module's own location (`Path(__file__)`), and
invoked IN-PROCESS via its own `main(argv)`/`main()` entrypoint — never
spawned as a child process. An unrecognized `cli` raises before that
directive dispatches (the other ready directives this pass are unaffected —
see `_execute_directives`).

Negative-spec:
    - Do NOT add a dispatch entry resolved via `getattr`/`importlib.
      import_module`/any brief-derived string — every `_CLI_DISPATCH` key is
      written by hand in this file, and every value is a fixed
      `Path(__file__)`-relative script path.
    - Do NOT call `subprocess.run`/`Popen`/`os.system` anywhere in this
      module — every consumes-manifest CLI is loaded and invoked in-process
      via `importlib.util.spec_from_file_location` + its own `main`
      entrypoint (`_load_cli_module`/`_invoke_cli_main`), never spawned.
    - Do NOT import or compose `coordinator_core.contract.apply_base`'s
      directive-execution engine (`execute_directives`/`resolve_cli`/
      `resolve_op`) — that module (D1) is a separate baton's anti-scope
      surface; this module's own execution engine is authored locally (see
      module docstring). The ONE named exception (C7,
      `docs/plans/2026-08-19-directives-name-an-op-not-a-cli.md`) is
      `apply_base.assert_dispatchable` — the single shared admission check
      against `authz.dispatchable.ASSEMBLER_DISPATCHABLE`, called from
      `_resolve_cli` below so the membership check is never hand-copied
      into three private bodies. It does not resolve, dispatch, or execute
      anything; it only raises.
    - Do NOT auto-resolve a `judgment_points[]` entry — a directive only
      ever fires off an EXPLICIT `decisions[jp_id]["disposition"]` whose OWN
      `resolves` list names it; an unresolved (or non-terminally-resolved)
      judgment point blocks every directive naming it in `depends_on`, never
      auto-fires one.
    - Do NOT treat `recommendation` on a judgment point as a control-flow
      input anywhere in `_execute_directives` — it is offer-only, per the
      shipped `build_judgment_point` contract's own docstring.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any, Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.ceremony_common.apply_halt import (
    UnrecognizedDirective,
    _directive_gate_open,
    _normalize_depends_on,
    advisory_breach_count,
    budget_advisory_mid_directive,
    budget_check_post_mutation,
    budget_check_pre_mutation,
    build_ceremony_halt_exit_codes,
    chosen_disposition,
    directive_progress,
    exit_code_label,
)
from coordinator_core.ceremony_common.json_payload_flag import (
    detect_conflicting_payload_channels,
    resolve_json_payload_flag,
)
from coordinator_core.ceremony_common import cli_dispatch as _shared_cli_dispatch
from coordinator_core.ceremony_common.apply_checkpoint import Checkpoint, open_checkpoint
from coordinator_core.ceremony_common.cli_dispatch import (
    resolve_cli_script_root,
    invoke_cli_main as _shared_invoke_cli_main,
    load_cli_module as _shared_load_cli_module,
)
from coordinator_core.ceremony_common.cli_rejection import (
    CliExitClass,
    describe_exit_class,
)
from coordinator_core.telemetry.composition_record import (
    flush_composition_record,
    make_fleet_budget,
)
from coordinator_core.cadence.period_mode import CATCH_UP_FLAG, CONCLUDE_FLAG, period_flag_error
from coordinator_core.workday_complete.brief import CONSUMES_MANIFEST, brief
from coordinator_core.contract.apply_base import assert_dispatchable
from coordinator_core.contract.apply_base import judgment_points_by_id as _judgment_points_by_id

if TYPE_CHECKING:
    from coordinator_core.composition_budget import CompositionBudget

# ---------------------------------------------------------------------------
# Exit-code contract (apply-side, 0-4) — SEPARATE from `brief.WorkdayExitCode`
# (0-3). computed-skills.md § Exit-code contract for a mutating half requires
# each half to pin its own enumeration; this one is never reused by brief().
# Built from the shared `ceremony_common.apply_halt` ladder (C2h) so this
# module's numbering can never independently drift from
# `workweek_complete.apply`'s own.
# ---------------------------------------------------------------------------
WorkdayApplyExitCode = build_ceremony_halt_exit_codes("WorkdayApplyExitCode")

_PROG = "workday-complete-apply"


#: THE closed dispatch table (security-load-bearing — see module docstring).
#: Every key is a literal member of `brief.CONSUMES_MANIFEST`, written here
#: by hand; every value is this module's own fixed, `Path(__file__)`-relative
#: script location under `coordinator/bin/`. Never mutated at runtime.
_CLI_SCRIPT_ROOT = resolve_cli_script_root()

_CLI_DISPATCH: dict[str, Path] = {
    name: _CLI_SCRIPT_ROOT / f"{name}.py" for name in CONSUMES_MANIFEST
}

_LOADED_MODULES: dict[str, ModuleType] = {}


def _resolve_cli(cli_name: str) -> Path:
    """The one seam `directives[].cli` ever passes through. Closed over a
    literal dict — an unrecognized name raises before any directive in the
    run dispatches. Additionally gated (C7) by the shared
    `apply_base.assert_dispatchable` admission check against
    `authz.dispatchable.ASSEMBLER_DISPATCHABLE["workday_complete"]` — no
    table dispatching a registered op is left with review-only admission."""
    if cli_name not in _CLI_DISPATCH:
        raise UnrecognizedDirective(
            f"workday_complete.apply: unrecognized cli {cli_name!r} — not a "
            f"member of the consumes-manifest {sorted(_CLI_DISPATCH)!r}"
        )
    assert_dispatchable("workday_complete", cli_name)
    return _CLI_DISPATCH[cli_name]


def _load_cli_module(cli_name: str) -> ModuleType:
    """Loads (once, cached) the script named by `cli_name` via a fixed
    literal path — never a brief-derived import target. Never spawns a
    subprocess. `_resolve_cli` (admission) runs BEFORE the cache check
    (F6, cold review 2026-08-19) so the control is a per-dispatch check,
    never merely a first-load one.

    Routes through the shared `ceremony_common.cli_dispatch.load_cli_module`
    primitive (C1/C5) rather than a private `importlib` copy — this
    module's own cache (`_LOADED_MODULES`) and `UnrecognizedDirective`-on-
    failure behaviour are unchanged; only the load mechanics themselves are
    now the ONE shared implementation. `_resolve_cli` (admission) still runs
    BEFORE either cache is touched, so a denied `cli` never reaches the
    shared primitive at all — `ValueError` from a genuinely unloadable spec
    is translated to `UnrecognizedDirective` to keep this module's own
    exception contract unchanged for its callers. The shared primitive
    always passes an explicit `SourceFileLoader` (superset behaviour — see
    `cli_dispatch`'s own module docstring, Contested behaviour 3), covering
    the extensionless bareword launcher shims this module's own prior
    no-explicit-loader call to `spec_from_file_location` could not load."""
    script_path = _resolve_cli(cli_name)
    if cli_name in _LOADED_MODULES:
        return _LOADED_MODULES[cli_name]
    module_name = f"_workday_complete_cli_{cli_name.replace('-', '_')}"
    try:
        module = _shared_load_cli_module(module_name, script_path)
    except ValueError as exc:
        raise UnrecognizedDirective(
            f"workday_complete.apply: could not load {cli_name!r} from {script_path}"
        ) from exc
    _LOADED_MODULES[cli_name] = module
    return module


def _invoke_cli_main(
    module: ModuleType, args: list[str], *, stdin_text: Optional[str] = None
) -> tuple[int, str, str, CliExitClass]:
    """Invokes `module.main` in-process (never a subprocess) — accepts
    either an `argv`-taking `main(argv)` or a zero-arg `main()` (the C1
    manifest's `workday-complete-step2_5-dirty-tree` script exposes the
    latter, calling `sys.exit` internally). Returns `(exit_code, stdout,
    stderr, exit_class)`: the resolved integer exit code (`main`'s own return value when
    it returns one, else the code a `SystemExit` it raises carries, else `0`
    on a clean fallthrough) paired with everything the call printed to
    stdout and, separately, to stderr.

    The fourth return value is `ceremony_common.cli_rejection.classify_cli_exit`'s
    verdict over this invocation: `CliExitClass.ARGV_REJECTED` when the
    callee raised `SystemExit(2)` with argparse-shaped stderr (the argv
    itself was rejected before any op-level code ran), else
    `CliExitClass.RETURNED` — including every zero-arg trampoline's own
    raised, semantic exit. This does not change `exit_code` itself or what
    a ceremony reports upward; it only names, for the caller, whether the
    exit code above actually means something the callee decided.

    Zero-arg `main()` trampolines (~16 consumes-manifest scripts, per the
    2026-07-26 arg-mismatch audit) are `def main() -> None` wrappers whose
    BODY still calls `sys.exit(op_main(sys.argv[1:]))` — they parse
    `sys.argv` themselves rather than accepting a caller-supplied argv. Left
    alone, calling `main_fn()` bare hands them the APPLY PROCESS's own
    `sys.argv` (e.g. `--decisions <json>`), silently discarding `args` and
    leaking unrelated tokens into the wrapped op. This splices `args` into
    `sys.argv` (with a dummy `argv[0]`, restored in `finally`) for the
    duration of the call so a directive's emitted args reach the op the
    same way they would for an `argv`-taking `main(argv)` — one fix here
    covers every zero-arg trampoline in the manifest, rather than patching
    each script's body individually.

    Stdin wiring (2026-07-26 backfill-leg fix, general to ANY directive that
    declares `stdin_from` — see `brief._directive`'s docstring): when
    `stdin_text` is not `None`, `sys.stdin` is swapped for a fresh
    `io.StringIO(stdin_text)` for the duration of the call and restored in
    `finally`, mirroring the `sys.argv` splice above. When `stdin_text` IS
    `None` (the overwhelming majority of directives — none of them declare
    `stdin_from`), `sys.stdin` is left completely untouched: this module
    never opens or redirects a stdin stream for a directive that didn't ask
    for one, so a directive with no producer can never block reading a real
    stdin. `module`'s own stdout is captured via `contextlib.redirect_stdout`
    rather than left to print straight through, so a downstream directive
    naming this one in its own `stdin_from` can consume the text; the caller
    (`_dispatch_directive`) re-emits it onto apply's own stdout afterward so
    ceremony-run visibility is unchanged.

    Stderr capture (2026-07-27 finding, mirrors `workstream_complete.apply`'s
    identical fix): `module`'s own stderr is captured the same way, via
    `contextlib.redirect_stderr` — a non-zero directive's diagnostic text
    (e.g. `wsc-tail.py`'s exit-2 diagnostics block, printed unconditionally
    to `sys.stderr`) was previously neither captured nor threaded into
    `_dispatch_directive`'s result dict at all, so it never reached
    `report["results"]`/`report["failed"]` — the one place a caller (the
    skill, the EM) could read it back. `_dispatch_directive` re-emits it
    onto apply's own stderr afterward, mirroring the stdout re-emission, so
    live console visibility is unchanged.

    Routes through the shared `ceremony_common.cli_dispatch.invoke_cli_main`
    primitive (C1/C5) — this module's own 4-tuple return shape IS the
    primitive's superset shape byte-for-byte (this module was the source of
    truth C1 built the primitive's signature from), so no narrowing or
    translation is needed here beyond the `ValueError`-on-no-`main`
    ->`UnrecognizedDirective` mapping this module's own exception contract
    already required."""
    try:
        return _shared_invoke_cli_main(module, args, stdin_text=stdin_text)
    except ValueError as exc:
        raise UnrecognizedDirective(
            f"workday_complete.apply: {module.__name__} exposes no main() entrypoint"
        ) from exc


def _dispatch_directive(
    directive: dict[str, Any], *, stdin_text: Optional[str] = None
) -> dict[str, Any]:
    module = _load_cli_module(directive["cli"])
    exit_code, stdout_text, stderr_text, exit_class = _invoke_cli_main(
        module, directive.get("args", []), stdin_text=stdin_text
    )
    if stdout_text:
        sys.stdout.write(stdout_text)
    if stderr_text:
        sys.stderr.write(stderr_text)
    return {
        "id": directive["id"],
        "cli": directive["cli"],
        "args": list(directive.get("args", [])),
        "exit_code": exit_code,
        "stdout": stdout_text,
        "stderr": stderr_text,
        "exit_class": exit_class.value,
    }


def _unload_cli_module(cli_name: str) -> None:
    """Drops every reference to a loaded CLI module (apply cache, shared
    `cli_dispatch` cache, `sys.modules`); a partial unload keeps it alive."""
    module = _LOADED_MODULES.pop(cli_name, None)
    script_path = _CLI_DISPATCH.get(cli_name)
    if script_path is not None:
        _shared_cli_dispatch._LOADED_MODULES.pop(str(script_path.resolve()), None)
    if module is not None:
        sys.modules.pop(module.__name__, None)


def _closed_by_resolved_jp(
    directive: dict[str, Any],
    jp_by_id: dict[str, dict[str, Any]],
    decisions: dict[str, Any],
) -> bool:
    """True when every judgment point gating `directive` carries a chosen disposition, so the
    closed gate is an answer ("skip") and not an open question. A missing decision, or a
    dependency that is no judgment point, keeps the directive `blocked`."""
    gating = [d for d in _normalize_depends_on(directive.get("depends_on")) if d in jp_by_id]
    return bool(gating) and all(
        chosen_disposition(decisions.get(d))
        or (isinstance(decisions.get(d), str) and decisions[d])
        for d in gating
    )


def _execute_directives(
    directives: list[dict[str, Any]],
    judgment_points: list[dict[str, Any]],
    decisions: dict[str, Any],
    composition_budget: "Optional[CompositionBudget]" = None,
    *,
    checkpoint: "Optional[Checkpoint]" = None,
) -> tuple[int, dict[str, Any]]:
    """THE directive-execution seam (halt contract). Iterates `directives`
    in list order; each entry whose gate is open (per
    `_directive_gate_open`) dispatches through the closed `_CLI_DISPATCH`
    table, each blocked entry is recorded (never dispatched, never silently
    dropped), and every OTHER ready directive still executes even when one
    entry is blocked or fails — the halt is PER-DIRECTIVE, never whole-run.

    Returns `(exit_code, report)`. `report["landed"]` names directive ids
    that dispatched AND exited 0; `report["blocked"]` names directive ids
    whose judgment-point gate stayed unresolved this pass (no disposition chosen);
    `report["skipped"]` names directive ids whose gate closed because a chosen disposition
    does not resolve them (e.g. `jp_day_goal_closeout=skip`), which never halts the run;
    `report["failed"]`
    names directive ids whose dispatch either raised OR returned a non-zero
    `exit_code` (2026-07-26 arg-mismatch audit, systemic finding 1: a
    directive previously joined `landed` after any dispatch that did not
    *raise* a Python exception, so an argparse usage error, a gate's
    business-fail, or any other non-zero exit read as ceremony success —
    the report was structurally incapable of showing the failure it was
    supposed to record). `report["degraded"]` names directive ids whose
    dispatch returned a non-zero `exit_code` while the directive itself
    carries `best_effort: True` (2026-08-08 "a best-effort directive cannot
    fail a ceremony" — emit-cadence's pre-conversion bash `|| echo ...
    skipped` fail-open shape had no directive-runner equivalent, so a
    transport hiccup on that one step read as a ceremony that needed
    reconciling). A `degraded` entry is NOT silence — it carries the same
    `{"id", "error"}` shape as `failed`, the operator still sees it, it
    simply never joins `failed` and therefore never moves the exit code.
    Exit code: `HALTED_AT_JUDGMENT` when anything was blocked and nothing
    failed; `PARTIAL_MUTATION` when something failed but something else
    also landed; `DIRECTIVE_FAILED` when something failed and nothing
    landed at all; `SUCCESS` when every directive either fired clean or
    only degraded (a `best_effort` non-zero exit alone does not prevent
    `SUCCESS`).

    Stdin wiring (2026-07-26 backfill-leg fix): `stdout_by_id` accumulates
    the captured stdout of every directive that LANDED this pass (exit 0),
    keyed by directive id. A directive naming a producer in `stdin_from`
    (see `brief._directive`'s docstring) is fed that producer's captured
    text via `_dispatch_directive`'s `stdin_text`. If the named producer
    never lands this pass — it failed, stayed blocked, or (a brief-authoring
    bug) is sequenced AFTER the consumer in `directives` — the consumer is
    recorded in `failed` WITHOUT dispatching: piping empty/absent stdin into
    a directive that expects real input is exactly the silent-Phase-B-no-op
    shape the memo reported, so refusing to dispatch (rather than feeding an
    empty stream and letting the CLI's own exit code decide) keeps the
    honesty property `e2f3a25f` established — the failure is visible on the
    id whose input was actually missing, not laundered through a downstream
    CLI's own no-input-is-success shortcut. An `already_satisfied` producer
    is a THIRD case, distinct from failed/blocked: it is genuinely in
    `landed` (see below) but produced no stdout this pass, so a `stdin_from`
    consumer naming it still refuses to dispatch — the refusal is correct,
    only the message differs, naming the id as already-satisfied-with-no-
    output rather than as never-landed (2026-08-08 defect C)."""
    jp_by_id = _judgment_points_by_id(judgment_points)
    landed: list[str] = []
    landed_this_pass: list[str] = []
    blocked: list[str] = []
    skipped: list[str] = []
    failed: list[dict[str, Any]] = []
    degraded: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    stdout_by_id: dict[str, str] = {}
    already_satisfied_ids: set[str] = set()
    resumed: list[str] = []
    resumed_args_changed: list[str] = []
    interrupted: list[str] = []
    last_use_of_cli: dict[str, int] = {}
    last_consumer_of: dict[str, int] = {}
    for index, directive in enumerate(directives):
        if directive.get("cli") is not None:
            last_use_of_cli[directive["cli"]] = index
        if directive.get("stdin_from") is not None:
            last_consumer_of[directive["stdin_from"]] = index
    interrupted_ids = checkpoint.interrupted_ids() if checkpoint is not None else frozenset()
    landed_ids = checkpoint.landed_ids() if checkpoint is not None else frozenset()

    pre_mutation_breach = budget_check_pre_mutation(composition_budget)
    if pre_mutation_breach is not None:
        return int(WorkdayApplyExitCode.DIRECTIVE_FAILED), {
            "landed": [],
            "blocked": [],
            "failed": [],
            "degraded": [],
            "results": [],
            "budget_breach": pre_mutation_breach,
        }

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
            if directive.get("already_satisfied"):
                continue
            _resolve_cli(directive["cli"])
    except UnrecognizedDirective as exc:
        return int(WorkdayApplyExitCode.DIRECTIVE_FAILED), {
            "landed": [],
            "blocked": [],
            "failed": [{"id": None, "error": str(exc)}],
            "degraded": [],
            "results": [],
        }

    def _release_producers(index: int) -> None:
        for producer in [p for p in stdout_by_id if last_consumer_of.get(p, -1) <= index]:
            del stdout_by_id[producer]

    for index, directive in enumerate(directives):
        if directive.get("already_satisfied"):
            landed.append(directive["id"])
            already_satisfied_ids.add(directive["id"])
            directive_progress(_PROG, directive["id"], "already-satisfied")
            continue
        if checkpoint is not None and directive["id"] in landed_ids:
            landed.append(directive["id"])
            resumed.append(directive["id"])
            if checkpoint.args_changed(directive["id"], directive.get("args", [])):
                resumed_args_changed.append(directive["id"])
            if directive["id"] in last_consumer_of:
                recorded = checkpoint.stdout_of(directive["id"])
                if recorded is not None:
                    stdout_by_id[directive["id"]] = recorded
            directive_progress(_PROG, directive["id"], "resumed")
            continue
        try:
            gate_open = _directive_gate_open(directive, jp_by_id, decisions)
        except Exception as exc:  # noqa: BLE001 - malformed envelope is per-directive
            failed.append({
                "id": directive["id"],
                "error": f"gate evaluation error: {type(exc).__name__}: {exc}",
            })
            directive_progress(_PROG, directive["id"], "failed")
            continue
        if not gate_open:
            if _closed_by_resolved_jp(directive, jp_by_id, decisions):
                skipped.append(directive["id"])
                directive_progress(_PROG, directive["id"], "skipped")
            else:
                blocked.append(directive["id"])
                directive_progress(_PROG, directive["id"], "blocked")
            continue

        stdin_from = directive.get("stdin_from")
        stdin_text: Optional[str] = None
        if stdin_from is not None:
            if stdin_from not in stdout_by_id:
                if stdin_from in already_satisfied_ids:
                    reason = (
                        f"stdin producer {stdin_from!r} was already-satisfied "
                        f"before this pass and produced no stdout to feed "
                        f"{directive['id']!r} — refusing to dispatch with "
                        "missing stdin rather than feeding an empty stream"
                    )
                else:
                    reason = (
                        f"stdin producer {stdin_from!r} did not land before "
                        f"{directive['id']!r} this pass (failed, blocked, or "
                        "not yet dispatched) — refusing to dispatch with "
                        "missing stdin rather than feeding an empty stream"
                    )
                failed.append({"id": directive["id"], "error": reason})
                directive_progress(_PROG, directive["id"], "failed")
                continue
            stdin_text = stdout_by_id[stdin_from]

        if checkpoint is not None:
            if directive["id"] in interrupted_ids:
                interrupted.append(directive["id"])
            checkpoint.record_dispatching(directive["id"])
        try:
            result = _dispatch_directive(directive, stdin_text=stdin_text)
        except Exception as exc:  # noqa: BLE001 - closed-table dispatch failure
            failed.append({
                "id": directive["id"],
                "error": f"{type(exc).__name__}: {exc}",
            })
            budget_advisory_mid_directive(composition_budget, directive["id"])
            directive_progress(_PROG, directive["id"], "failed")
            if last_use_of_cli[directive["cli"]] <= index:
                _unload_cli_module(directive["cli"])
            _release_producers(index)
            continue
        if last_use_of_cli[directive["cli"]] <= index:
            _unload_cli_module(directive["cli"])
        stdout_text = result.pop("stdout", "") or ""
        result["stdout_bytes"] = len(stdout_text.encode("utf-8"))
        budget_advisory_mid_directive(composition_budget, directive["id"])
        if result.get("exit_code", 0) != 0:
            error = (
                f"{directive['cli']} exited {result['exit_code']} "
                f"(args={result.get('args', [])})"
            )
            exit_class_note = describe_exit_class(
                CliExitClass(result.get("exit_class", CliExitClass.RETURNED.value))
            )
            if exit_class_note:
                error = f"{error} — {exit_class_note}"
            stderr_text = (result.get("stderr") or "").strip()
            if stderr_text:
                error = f"{error} — stderr: {stderr_text}"
            entry = {"id": directive["id"], "error": error}
            if directive.get("best_effort"):
                degraded.append(entry)
            else:
                failed.append(entry)
            directive_progress(_PROG, directive["id"], "failed")
            results.append(result)
            _release_producers(index)
            continue
        results.append(result)
        landed.append(directive["id"])
        landed_this_pass.append(directive["id"])
        directive_progress(_PROG, directive["id"], "landed")
        is_producer = directive["id"] in last_consumer_of
        if is_producer:
            stdout_by_id[directive["id"]] = stdout_text
        if checkpoint is not None:
            checkpoint.record_landed(
                directive["id"],
                directive.get("args", []),
                stdout_text if is_producer else None,
            )
        _release_producers(index)

    for cli_name in list(_LOADED_MODULES):  # last-use unload skips a CLI whose final directive never dispatched
        _unload_cli_module(cli_name)

    report = {
        "landed": landed,
        "blocked": blocked,
        "skipped": skipped,
        "failed": failed,
        "degraded": degraded,
        "results": results,
        "budget_advisory_breaches": advisory_breach_count(composition_budget),
    }
    if checkpoint is not None:
        report["resumed"] = resumed
        report["interrupted"] = interrupted
        if resumed_args_changed:
            report["resumed_args_changed"] = resumed_args_changed

    if failed and landed:
        report["partial_state"] = {
            "landed_this_pass": landed_this_pass,
            "push_landed": "d_step3_consolidate" in landed,
            "resume": (
                "Rerun the same apply; directives landed this pass resume from the checkpoint."
            ),
        }
        return int(WorkdayApplyExitCode.PARTIAL_MUTATION), report
    if failed:
        return int(WorkdayApplyExitCode.DIRECTIVE_FAILED), report
    if blocked:
        return int(WorkdayApplyExitCode.HALTED_AT_JUDGMENT), report
    post_mutation_breach = budget_check_post_mutation(composition_budget)
    if post_mutation_breach is not None:
        report["budget_breach"] = post_mutation_breach
    return int(WorkdayApplyExitCode.SUCCESS), report


def _period_kwargs(catch_up: bool, conclude: bool) -> dict[str, bool]:
    """Only the period flags that were given, so a no-flag call keeps its pre-catch-up shape."""
    return {k: True for k, on in (("catch_up", catch_up), ("conclude", conclude)) if on}


def apply(
    *,
    decisions: Optional[dict[str, Any]] = None,
    for_date: Optional[str] = None,
    only_mode: bool = False,
    catch_up: bool = False,
    conclude: bool = False,
    no_push: bool = False,
) -> tuple[int, dict[str, Any]]:
    """`apply()` — recomputes the brief in-process (never trusts a
    caller-supplied decision object) and executes every execution-ready
    `directives[]` entry per the halt contract. `decisions` is the EM-
    resolved `{judgment_point_id: {disposition, ...}}` map — omitted
    entries leave their gated directives blocked, not auto-fired.

    `for_date`/`only_mode` (default `None`/`False` — reproduces prior
    behavior byte-for-byte when omitted) are threaded straight into the
    `brief(decisions=..., for_date=..., only_mode=...)` recompute call
    below, unvalidated here: `brief()` already regex-gates and
    `date.fromisoformat`-validates `for_date`, returning
    `WorkdayExitCode.USAGE` with an `error` key on a malformed value, and
    the non-zero-`brief_exit_code` branch immediately below already maps
    ANY non-zero brief exit (USAGE included) to
    `WorkdayApplyExitCode.TRANSPORT_FAIL` carrying that same `error`
    message — so a bad `--for-date` surfaces here exactly as it does
    through `brief.main`, with no separate validation needed in this
    module. They date-scope `d_step3_5_backfill_phase_b` ONLY — see
    `brief._build_directives`'s docstring for the exact args shape; every
    other directive in the recomputed envelope is unaffected.

    `catch_up`/`conclude` are threaded into the recompute so the executed `directives[]` is the
    brief's: under catch-up no concluding directive exists to run.

    Constructs a fresh composition budget (never module-level — see
    `telemetry.composition_record`'s own PER-CALL FACTORY note) and flushes
    exactly one record for it in a `finally`, regardless of outcome
    (§ `flush_composition_record`'s own docstring).
    """
    composition_budget = make_fleet_budget("workday_complete")
    outcome = "directive_failed"
    exit_label = None
    try:
        brief_exit_code, envelope = brief(
            decisions=decisions,
            for_date=for_date,
            only_mode=only_mode,
            **({"no_push": True} if no_push else {}),
            **_period_kwargs(catch_up, conclude),
        )
        if brief_exit_code != 0:
            transport_fail_report = {
                "error": envelope.get("error", "brief() did not resolve an actionable plan"),
                "landed": [],
            }
            exit_label = exit_code_label(
                int(WorkdayApplyExitCode.TRANSPORT_FAIL), transport_fail_report
            )
            return int(WorkdayApplyExitCode.TRANSPORT_FAIL), transport_fail_report

        directives = envelope.get("directives", [])
        judgment_points = envelope.get("judgment_points", [])
        effective_decisions = decisions if decisions is not None else envelope.get("decisions", {})

        checkpoint = open_checkpoint(
            Path.cwd(), "workday-complete", for_date=for_date, only_mode=only_mode
        )
        exit_code, report = _execute_directives(
            directives,
            judgment_points,
            effective_decisions,
            composition_budget=composition_budget,
            checkpoint=checkpoint,
        )
        if checkpoint.stale_checkpoint:
            report["stale_checkpoint"] = checkpoint.stale_checkpoint
        if exit_code == int(WorkdayApplyExitCode.SUCCESS):
            checkpoint.finish()
        exit_label = exit_code_label(exit_code, report)
        if exit_code == int(WorkdayApplyExitCode.SUCCESS):
            outcome = "success"
        elif exit_code == int(WorkdayApplyExitCode.PARTIAL_MUTATION):
            outcome = "partial_mutation"
        return exit_code, report
    finally:
        flush_composition_record(composition_budget, outcome, exit_code_label=exit_label)


def main(argv: list[str]) -> int:
    """`main()`'s `apply` dispatch arm — `--decisions <json>` (or its
    file-borne sibling `--decisions-file <path>`), `--for-date <date>`, and
    `--only` are the supported flags, mirroring
    `brief.main`'s own `--for-date`/`--only` spelling (this module keeps
    its existing hand-rolled token loop rather than switching to
    `brief.main`'s argparse, matching this file's established style).
    `--for-date`/`--only` are forwarded verbatim to `apply()`'s same-named
    kwargs, which thread them into the recomputed brief — see `apply()`'s
    docstring for the date-scope contract and the brief-USAGE ->
    TRANSPORT_FAIL propagation. A `--for-date` with a missing value fails
    the same way a `--decisions` with a missing value already does.

    `--result-file <path>` writes the run's report JSON to `path` on every exit path (a refusal
    writes `{"error", "exit_code": 3}`; an exception escaping `apply()` writes
    `exit_code: null` and re-raises). Absent, nothing is written."""
    result_path = _prescan_result_file(argv)
    try:
        exit_code, payload = _run(argv)
    except Exception as exc:  # noqa: BLE001 - recorded, then re-raised unchanged
        if result_path is not None:
            try:
                _write_result(result_path, {"error": f"{type(exc).__name__}: {exc}", "exit_code": None})
            except OSError:
                pass  # the original exception is the signal; an unwritable result file must not replace it
        raise
    if result_path is not None:
        _write_result(result_path, payload)
    return exit_code


def _prescan_result_file(argv: list[str]) -> Optional[str]:
    """The `--result-file` value, found before any refusal can return; `None` if absent or valueless."""
    if "--result-file" in argv:
        at = argv.index("--result-file")
        if at + 1 < len(argv) and not argv[at + 1].startswith("--"):
            return argv[at + 1]
    return None


def _write_result(path: str, payload: dict[str, Any]) -> None:
    atomic_write_bytes(path, json.dumps(payload, indent=2, sort_keys=True).encode("utf-8"))


def _refuse(message: str) -> tuple[int, dict[str, Any]]:
    print(f"workday-complete-apply: {message}", file=sys.stderr)
    return int(WorkdayApplyExitCode.TRANSPORT_FAIL), {
        "error": message,
        "exit_code": int(WorkdayApplyExitCode.TRANSPORT_FAIL),
    }


def _run(argv: list[str]) -> tuple[int, dict[str, Any]]:
    decisions: Optional[dict[str, Any]] = None
    for_date: Optional[str] = None
    only_mode = False
    catch_up = False
    conclude = False
    no_push = False
    conflict = detect_conflicting_payload_channels(argv)
    if conflict is not None:
        return _refuse(conflict)
    i = 0
    while i < len(argv):
        tok = argv[i]
        if (payload := resolve_json_payload_flag(argv, i)).consumed:
            if payload.error is not None:
                return _refuse(payload.error)
            decisions = payload.value
            i += payload.consumed
        elif tok == "--for-date":
            if i + 1 >= len(argv):
                return _refuse("--for-date requires a value")
            for_date = argv[i + 1]
            i += 2
        elif tok == "--result-file":
            if i + 1 >= len(argv):
                return _refuse("--result-file requires a value")
            i += 2
        elif tok == "--only":
            only_mode = True
            i += 1
        elif tok == CATCH_UP_FLAG:
            catch_up = True
            i += 1
        elif tok == "--no-push":
            no_push = True
            i += 1
        elif tok == CONCLUDE_FLAG:
            conclude = True
            i += 1
        else:
            return _refuse(f"unrecognized argument {tok!r}")

    refusal = period_flag_error(
        catch_up=catch_up, conclude=conclude, only_mode=only_mode, for_date=for_date
    )
    if refusal is not None:
        return _refuse(refusal)

    exit_code, report = apply(
        decisions=decisions,
        for_date=for_date,
        only_mode=only_mode,
        **({"no_push": True} if no_push else {}),
        **_period_kwargs(catch_up, conclude),
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return exit_code, report


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
