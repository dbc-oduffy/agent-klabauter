"""
coordinator_core.baton_assemble.apply -- the `baton-assemble apply` computed-
skill engine: the MUTATING half `brief()`'s read-only decision object hands
off to.

Purpose: recomputes the brief in-process from `(kind, artifact_path)` (never
trusts a caller-supplied decision object), then executes the brief's
`directives[]` through a CLOSED, literal dispatch table -- CONSUMING
`coordinator_core.contract.apply_base` for the directive-execution engine,
dependency ordering, CLI-resolution seam, session-identity propagation, and
scoped-commit discipline (the second real apply/dispatch half named by DR-092
as the un-defer trigger; `apply_base` already ships, this module composes it
from the start rather than mirroring pickup_assemble's own now-superseded
local copy -- see `coordinator_core/contract/apply_base.py`'s own module
docstring for the C2 amendment history).

This module keeps only what is genuinely baton-specific: its own closed
`_CLI_DISPATCH` table, the handler bodies binding each directive `cli` name
to the existing atomic CLI/op it names, `_run_git` (the in-process git
read-model), and the `apply()` orchestration (brief-recompute, session
identity, scoped commit).

Contract (frozen, reviewed): coordinator-content-repo coordinator/docs/wiki/computed-skills.md
Spec backlink: docs/plans/2026-07-24-computed-skills-b4-baton-branch-lifecycle.md,
chunk C1

RESUME MODEL (2026-07-29 break-class fix): there is no `--continue`/`--resume`
flag and no persisted run-state file. `apply_base.execute_directives` has no
rollback -- a raised handler returns `APPLY_EXIT_PARTIAL_MUTATION` with whatever
already landed, plus d1's compensator pass -- so the sanctioned resume path is
RE-RUNNING THE IDENTICAL COMMAND. `apply()` already recomputes `brief()` from
`(kind, artifact_path)` on every call, and `brief()` now derives each directive's
`already_satisfied` from on-disk state (see `coordinator_core/baton_assemble/
__init__.py`'s `_resume_recorded_successor_path` and `_build_directives`'s d1
block), so the second run IS the continuation. A run-state file was considered
and rejected: it would be a second source of truth for facts the artifacts
already carry, with its own staleness question and its own thing for an operator
to remember. Live on 2026-07-29 the absent resume left the operator hand-running
d2/d5/d6 one directive at a time -- the "relocated transcription" the project's
own north-star discharge test forbids.

PRISTINE-SCAFFOLD PREDICATE (2026-07-30): two sites here decide whether a
successor file on disk may be DELETED -- `_compensate_d1_scaffold` (after a
partial abort) and d6's own inline `_cleanup_successor`. Both consult the one
predicate, `_is_pristine_generator_scaffold`, which answers "does this file carry
anything the scaffold generator did not write" by re-rendering
`coordinator-doc-new`'s own template through
`coordinator-doc-new`'s own scaffolder function and comparing bytes. It composes
the generator rather than re-deriving what a template looks like, records
nothing, and fails SAFE in one direction only: every uncertainty declines to
delete.

Negative-spec:
    - Do NOT add a `--continue`/`--resume` flag or a persisted run-state file --
      re-running the identical invocation is the resume path, by design (see
      RESUME MODEL above).
    - Do NOT hand-roll a second answer to "is this file a pristine scaffold" --
      `_is_pristine_generator_scaffold` is the one home, and it works by CALLING
      the generator. A local placeholder-marker/heuristic check beside it is the
      exact shape the 2026-07-30 fix retired.
    - Do NOT derive a directive's satisfaction predicate in THIS module -- every
      one is computed once, at `brief()` time, by `_build_directives`; this
      module only reports what it was handed (`_collect_replayed_directives`).
    - Do NOT add a dispatch entry that resolves `cli` via `getattr`,
      `importlib`, or any brief-derived string -- every entry in
      `_CLI_DISPATCH` is a literal key written by hand in this file.
    - Do NOT re-derive `apply_base`'s directive-ordering/judgment-gating/
      scoped-commit logic locally -- consume it (anti-scope: never edit
      `coordinator_core/contract/apply_base.py` from this module).
    - Do NOT trust a caller-supplied decision object as the mutation plan --
      `apply()` recomputes `brief()` itself from `(kind, artifact_path)`.
    - Do NOT stage or commit with `git add -A`/`git add .`/a bare `git
      commit` -- every git call names its one resolved artifact path as an
      explicit pathspec (via `apply_base.scoped_commit`).
"""
from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from coordinator_core import timestamps
from coordinator_core.bin_lib_binding import ensure_bin_lib_bound
from coordinator_core.ceremony_common.json_payload_flag import (
    detect_conflicting_payload_channels,
    resolve_json_payload_flag,
)
from coordinator_core.module_load_lock import held_during_load
from coordinator_core.contract import apply_base
from coordinator_core.contract.apply_base import (
    APPLY_EXIT_OK,
    APPLY_EXIT_TRANSPORT_FAIL,
    OutOfRepoPath,
    UnrecognizedDirective,
    assert_in_repo_root,
)
from coordinator_core.baton_assemble import (
    _resolve_current_session_id,
    validate_decisions_shape,
)
from coordinator_core.lifecycle_constants import HANDOFF_TERMINAL_DEPLOYMENT
from coordinator_core.frontmatter.primitives import (
    read_fm_field_unquoted,
    split_frontmatter,
)
from coordinator_core.session.output_tree_layout import locate
from coordinator_core.session.record_homes import home_rel
from coordinator_core.telemetry.composition_record import (
    flush_composition_record,
    make_fleet_budget,
)

# Import side-effect only: triggers each op module's register_op(...) so
# _invoke_op_in_process's entry-seam dispatch below resolves via a direct
# registry hit rather than a lazy-import fallback -- the established
# pattern in ops/cutover_advance.py, et al. Originally added
# to fix a live break (get_op_handler() alone, with no import trigger, returned
# None for an op whose owning module was never otherwise imported in this
# process -- `{"error": "unrecognized op 'handoff.stamp_phase'", "failed_directive":
# "d3", ...}` from _dispatch_handoff_stamp_phase); get_op_handler() self-resolves
# a MISS since 2026-07-25 (see coordinator_core/ipc.py), so this pre-import is now
# belt-and-braces, not strictly required for correctness. handoff.stamp_phase's
# own directive is no longer emitted by _build_directives (see
# coordinator_core/baton_assemble/__init__.py's module docstring), but the
# dispatch-table entry below stays correct/dispatchable -- import kept for
# hygiene, not dead weight left silently broken.
import coordinator_core.ops.handoff_author_fork  # noqa: F401
import coordinator_core.ops.handoff_phase_stamp  # noqa: F401
import coordinator_core.ops.handoff_archive_transition  # noqa: F401

# d6's door; rewire history: coordinator_core/tests/test_housekeeping_is_
# the_one_job.py :: _PERMITTED_DIRECT_IMPORTERS (canonical site). Same
# REGISTRATION-TRIGGER role as the imports above, and load-bearing for the
# same reason: `_invoke_op_in_process` resolves out of
# `coordinator_core.ipc`'s registry, which is empty for a module never
# imported. `handoff_archive_transition` above stays imported alongside it
# -- `housekeeping.cycle` reaches that module's `_handler` as a LIBRARY for
# its targeted-transition leg, so the module must load either way.
import coordinator_core.housekeeping.cycle  # noqa: F401

# `handoff.transition` (verb="claim") is the single writer d6's ledger
# reconcile delegates its re-stamp to (`_reconcile_claim_from_ledger`). The
# import is the REGISTRATION TRIGGER, not decoration: `_invoke_op_in_process`
# resolves handlers out of `coordinator_core.ipc`'s registry, which is empty
# for an op whose module was never imported -- the exact defect that surfaced
# once as `unrecognized op 'handoff.stamp_phase'` (see this module's d3 note).
import coordinator_core.ops.handoff_transition  # noqa: F401
from coordinator_core.win_portability import no_console_creationflags

_NO_CONSOLE = no_console_creationflags()

_SESSION_ENV_VARS = ("COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID")
_SESSION_ENV_READ_ORDER = (
    "COORDINATOR_SESSION_ID",
    "CLAUDE_SESSION_ID",
    "CLAUDE_CODE_SESSION_ID",
)


def _run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, **_NO_CONSOLE
    )


# ---------------------------------------------------------------------------
# Directive handlers -- each binds a `directives[].cli` name to the ONE
# existing atomic CLI/op it names. Every handler receives `(args, repo_root)`
# and returns a detail dict; a raised exception is caught by
# `apply_base.execute_directives` and surfaced as `APPLY_EXIT_PARTIAL_MUTATION`.
# ---------------------------------------------------------------------------


_DOC_NEW_RUN_LOCK = threading.RLock()


def _doc_new_reported_path(stdout: str, repo_root: Path) -> Optional[str]:
    """The path coordinator-doc-new printed as its last stdout line, repo-relative
    POSIX when it lies under `repo_root`, else as printed (POSIX-normalised)."""
    lines = [ln.strip() for ln in stdout.splitlines() if ln.strip()]
    if not lines:
        return None
    printed = lines[-1]
    candidate = Path(printed)
    if candidate.is_absolute():
        try:
            return candidate.resolve().relative_to(repo_root.resolve()).as_posix()
        except (OSError, ValueError):
            return printed.replace("\\", "/")
    return printed.replace("\\", "/")


def _state_root_in_process(central: bool = False) -> Optional[str]:
    """The generator's `_resolve_state_root` without its child interpreter: this
    engine's own `coordinator_core.state_root`, which that child would import.
    None on any failure, the generator's own degrade contract."""
    from coordinator_core.state_root import coordinator_state_root

    try:
        return coordinator_state_root(central=central) or None
    except RuntimeError:
        return None


def _dispatch_coordinator_doc_new(args: list[str], repo_root: Path) -> dict[str, Any]:
    """Runs `coordinator-doc-new` IN-PROCESS (never a child interpreter) and
    returns the path it ACTUALLY wrote as `output_path` -- the month-sharded
    path, which can differ from the `--out=` token d1 was handed.

    The generator is cwd-anchored (repo root, safe-write roots, schema
    validation all key off the process cwd) and peeks `sys.argv` for `--type`,
    so both are pinned to the target repo for the call under
    `_DOC_NEW_RUN_LOCK` and restored in `finally`.

    Negative-spec: does NOT recompute the month shard -- the output path is the
    one the generator reported.
    """
    import os

    from coordinator_core.ceremony_common.cli_dispatch import invoke_cli_main

    repo_root = Path(repo_root)
    module = _load_doc_new_module()
    with _DOC_NEW_RUN_LOCK:
        saved_cwd = os.getcwd()
        saved_argv = sys.argv
        saved_state_root = module._resolve_state_root
        os.chdir(repo_root)
        sys.argv = ["coordinator-doc-new", *args]
        module._resolve_state_root = _state_root_in_process
        try:
            exit_code, stdout, stderr, _exit_class = invoke_cli_main(module, list(args))
        finally:
            module._resolve_state_root = saved_state_root
            sys.argv = saved_argv
            os.chdir(saved_cwd)
    if exit_code != 0:
        raise RuntimeError(f"coordinator-doc-new {args}: failed (rc={exit_code}): {stderr.strip()}")
    return {
        "cli": "coordinator-doc-new",
        "args": args,
        "stdout": stdout.strip(),
        "output_path": _doc_new_reported_path(stdout, repo_root),
    }


def _dispatch_lint_frontmatter(args: list[str], repo_root: Path) -> dict[str, Any]:
    from coordinator_core.resolution.facade import resolve_operator_config

    agent_klabauter_bin = resolve_operator_config()["agent_klabauter_bin"]
    cli = str(Path(agent_klabauter_bin) / "lint-frontmatter.py")
    proc = subprocess.run(
        [sys.executable, cli, *args], cwd=repo_root, capture_output=True, text=True, **_NO_CONSOLE
    )
    if proc.returncode != 0:
        raise RuntimeError(f"lint-frontmatter {args}: failed (rc={proc.returncode}): {proc.stderr.strip()}")
    return {"cli": "lint-frontmatter", "args": args}


def _dispatch_session_claim_cli(args: list[str], repo_root: Path) -> dict[str, Any]:
    if args[0] == "follow-handoff-claim":
        # invariant: the claim leaves the predecessor only once its successor is filled. A re-run without a
        # path finds its predecessor through this claim; moved early, it takes the scaffold for the predecessor.
        unfilled = _unfilled_live_handoff_reasons(repo_root, args[3])
        if unfilled:
            return {
                "cli": "session-claim-cli",
                "args": args,
                "degraded": {"reason": "claim-move-waits-for-fill", "successor": args[3], "unfilled": unfilled},
            }
    return _run_session_claim_cli(args, repo_root)


def _unfilled_live_handoff_reasons(repo_root: Path, basename: str) -> list[str]:
    """Why the live handoff `basename` is still a scaffold; empty when it is filled or not on disk."""
    rel = locate(str(repo_root), f"{home_rel('handoffs')}/{basename}")
    return _unfilled_scaffold_reasons(repo_root, rel) if (repo_root / rel).is_file() else []


def _run_session_claim_cli(args: list[str], repo_root: Path) -> dict[str, Any]:
    from coordinator_core.resolution.facade import resolve_operator_config

    agent_klabauter_bin = resolve_operator_config()["agent_klabauter_bin"]
    cli = str(Path(agent_klabauter_bin) / "session-claim-cli.py")
    proc = subprocess.run(
        [sys.executable, cli, *args], cwd=repo_root, capture_output=True, text=True, **_NO_CONSOLE
    )
    if proc.returncode != 0:
        raise RuntimeError(f"session-claim-cli {args}: failed (rc={proc.returncode}): {proc.stderr.strip()}")
    return {"cli": "session-claim-cli", "args": args}


def _invoke_op_in_process(op_name: str, params: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    """Invokes a registered `coordinator_core.ipc` op handler directly
    in-process (no UDS hop) -- used for directives naming an op rather than
    a standalone `bin/` CLI (e.g. `handoff.stamp_phase`, `handoff.author_fork`).

    `repo_root` arrives here as the resolved WORKTREE root (`resolve_repo_root()`
    runs `git rev-parse --show-toplevel` -- see `apply()` below), but ops are
    keyed per `coordinator_core.ipc.OP_KEY_SCOPE`/`_OP_KEY_SCOPE` (the SAME table
    `ipc.py`'s own `resolve_op_repo_key` consults for the UDS transport path) --
    reused here rather than re-derived, so this in-process shortcut never drifts
    from the transport path's op-scope classification. A `"common_dir"`-scoped op
    (e.g. `handoff.stamp_phase`, `handoff.author_fork`) MUST receive
    `git_common_dir(worktree_root)`, mirroring `ipc.py`'s own conversion --
    handing it the raw worktree root instead lands one directory ABOVE the repo
    once the handler takes `.parent` (main_worktree_root's documented contract),
    which is the exact defect this conversion fixes for
    `handoff.author_fork`/`handoff.stamp_phase`. A `"show_top"`-scoped op gets the
    worktree root unconverted; a `"none"`-scoped op gets `None`, matching
    `resolve_op_repo_key`'s own "no repo state accessed" contract.

    SYNC AND ASYNC HANDLERS BOTH: the call goes through
    `coordinator_core.warm.entry_seam.reentrant_dispatch`, which drives a
    coroutine op to completion and calls a sync op directly -- `fleet.archive_
    terminal_handoffs`, `session.sweep_consumed_handoffs` and
    `handoff.housekeeping` are sync at their op boundary, only their commit leg
    is a coroutine. An unregistered or suspended op surfaces as
    `UnrecognizedDirective`.
    """
    from coordinator_core.ipc import OP_KEY_SCOPE
    from coordinator_core.lifecycle import git_common_dir
    from coordinator_core.warm.entry_seam import OpUnavailableError, reentrant_dispatch

    scope = OP_KEY_SCOPE.get(op_name, "none")
    if scope == "common_dir":
        op_repo_root: Optional[Path] = git_common_dir(repo_root)
    elif scope == "show_top":
        op_repo_root = repo_root
    else:
        op_repo_root = None

    try:
        return reentrant_dispatch(op_name, params, repo_root=op_repo_root)
    except OpUnavailableError as exc:
        raise UnrecognizedDirective(f"unrecognized op {op_name!r}") from exc


def _dispatch_handoff_stamp_phase(args: list[str], repo_root: Path) -> dict[str, Any]:
    """Stamps `handoff_phase` onto an existing handoff via the
    `handoff.stamp_phase` op.

    FAIL POSTURE (key on the op's exit_code -- and note this is the OPPOSITE
    call from `_dispatch_handoff_supersede_predecessor` below, deliberately):
    the right predicate is per-op, not a house rule. `handoff.stamp_phase`
    returns `exit_code:1` for every one of its own `_err(...)` paths
    (missing/invalid param, path escaping `state/handoffs/`, handoff not found
    on disk, lock timeout, read/write failure) and `exit_code:0` for both a
    real write and an already-converged byte-identical no-op -- so exit_code IS
    the failure signal here, and `applied` is NOT: `applied:False` at
    `exit_code:0` is a legitimate converged no-op, and raising on it would fail
    every re-run of an already-stamped handoff. `supersede_predecessor` reads
    `superseded` instead precisely because ITS op returns `exit_code:0` on a
    graceful retain, which exit_code cannot distinguish from success.

    Without this raise the handler swallowed failure the same way
    `_dispatch_handoff_author_fork` did before its third-generation fix
    documented below: `_invoke_op_in_process` returns the op's error dict as an
    ordinary value, and `apply_base.execute_directives` treats only a RAISED
    exception as failure, so a failed stamp would land in `landed` under a
    green `APPLY_EXIT_OK`. Latent when written (`_build_directives` does not
    emit this directive for `kind=handoff` -- d1's scaffold stamps
    `handoff_phase:continuation` itself), but the handler stays registered in
    `_CLI_DISPATCH`, one emission decision away from live. Reported by
    coordinator-content-repo-em, 2026-07-29 cross-repo memo."""
    artifact_path = args[0] if args else ""
    result = _invoke_op_in_process(
        "handoff.stamp_phase", {"handoff_path": artifact_path}, repo_root
    )
    if result.get("exit_code") != 0:
        raise RuntimeError(
            "handoff.stamp_phase failed to stamp handoff_phase onto "
            f"{artifact_path!r} (exit_code={result.get('exit_code')!r}, "
            f"applied={result.get('applied')!r}, error={result.get('error')!r}) "
            "-- aborting rather than reporting a green apply() over an "
            "unstamped handoff"
        )
    return {"cli": "handoff.stamp_phase", "args": args, "result": result}


class _CarryGatePredecessorUnreadable(RuntimeError):
    """Raised by `_dispatch_handoff_carry_gate` when the predecessor handoff
    path is missing, unreadable, or does not carry parseable frontmatter --
    DISTINCT from `CarryGateError`/a gate refusal, so a caller inspecting the
    exception class (or the CLI's exit contract this module composes) can
    tell "the predecessor is unreadable" from "the predecessor's carried
    items declare undeclared state" without string-matching a message."""


def _dispatch_handoff_carry_gate(args: list[str], repo_root: Path) -> dict[str, Any]:
    """kind=handoff's d7: the disposition gate for the PREDECESSOR's own
    `## Carried Forward` items, run INSIDE `apply()`'s transaction rather
    than hand-invoked from `/handoff`'s SKILL.md prose -- see this module's
    own plan backlink (docs/plans/2026-08-10-the-carry-gate-nobody-put-
    inside-the-transaction.md) for why "the operator remembers to run a CLI"
    is the exact shape this fix exists to remove.

    Reads the predecessor's `carried_items` frontmatter array directly and
    calls `coordinator_core.ops.handoff_carry_gate.evaluate_gate` IN-PROCESS
    -- `handoff_carry_gate` is deliberately NOT a registered op (no
    `handoff.carry_gate` entry in `_registry_map.py`/`op_scopes.py`/
    `authz/classification.py`), so `_invoke_op_in_process` is not the seam
    here.

    FAIL POSTURE (models `_dispatch_handoff_stamp_phase` above): a non-ok
    `GateResult` RAISES -- `apply_base.execute_directives` treats only a
    raised exception as failure, and `evaluate_gate`'s own return value is an
    ordinary value that would otherwise land in `landed` under a green
    `APPLY_EXIT_OK` (the exact defect `_dispatch_handoff_author_fork` and
    `_dispatch_handoff_stamp_phase` were each fixed for). The gate's own
    per-item violation lines are preserved VERBATIM in the raised message --
    they already name the `carry_id` and the concrete reason, so re-wording
    them destroys the actionable part.

    A missing/unreadable predecessor file, or one with no parseable
    frontmatter, raises `_CarryGatePredecessorUnreadable` -- a DISTINCT error
    class from a gate refusal (`RuntimeError` carrying the gate's own
    `CarryGateError`), mirroring `coordinator/bin/handoff-carry-gate`'s own
    CLI exit contract (1 = refusal, 2 = malformed/unreadable/usage).

    Read/parse/validate of the predecessor's `carried_items` array is NOT
    reimplemented here -- it calls
    `coordinator_core.ops.handoff_carry_gate.read_carried_items` (the same
    read path the `handoff-carry-gate` CLI's own `main()` uses) and maps its
    `CarryGateError` onto `_CarryGatePredecessorUnreadable`, so a future
    malformed-input check added there is inherited automatically rather than
    drifting out of sync with a second copy. See Review:
    coordinatorcode-reviewer-625ab891 finding 1."""
    from coordinator_core.ops.handoff_carry_gate import CarryGateError, evaluate_gate, read_carried_items

    predecessor_path = args[0] if args else ""
    target = repo_root / predecessor_path
    try:
        items = read_carried_items(str(target))
    except CarryGateError as exc:
        raise _CarryGatePredecessorUnreadable(
            f"handoff-carry-gate: {predecessor_path!r} at {target}: {exc}"
        ) from exc
    except OSError as exc:
        raise _CarryGatePredecessorUnreadable(
            f"handoff-carry-gate: could not read predecessor {predecessor_path!r} "
            f"at {target}: {exc}"
        ) from exc

    result = evaluate_gate(items)
    if not result.ok:
        raise RuntimeError(
            "handoff-carry-gate REFUSED -- "
            f"{predecessor_path!r} carries carried_items with undeclared "
            "state:\n" + "\n".join(result.violations)
        )
    return {"cli": "handoff-carry-gate", "args": args, "result": {"ok": True}}


def _dispatch_handoff_author_fork(args: list[str], repo_root: Path) -> dict[str, Any]:
    """kind=spinoff's d3 directive: STAMPS the five origin_* provenance fields
    onto d1's already-minted readable-slug artifact, via `handoff.author_fork`'s
    stamping-mode contract (`params["handoff_path"]` present -- see that op's
    module docstring "Stamping mode" section). d3 does NOT author a second
    file -- that was the bug this rewrite closes (Option A, ratified
    2026-07-27): d1 (`coordinator-doc-new --type=spinoff`) mints the ONE file
    the operator keeps; it previously carried zero origin_* provenance while a
    second, orphaned file d3 authored from scratch carried the correct
    provenance and was never read by anything downstream.

    args (6 slots, positional, per `_build_directives`'s d3 emission):
        [origin_handoff, origin_handoff_id, origin_session, origin_plan_id,
         origin_goal_id, handoff_path]
    `handoff_path` is d1's own `lineage["output_path"]` -- the fresh path d1
    scaffolded THIS run, i.e. the stamp target. `origin_goal_id` arrives as a
    single ';'-joined string (JSON/list values do not survive a flat `args:
    list[str]` directive shape) and is split back into a list here; empty
    string means "no goal ids" (op self-resolves).

    Previous defects fixed here (both were silent -- neither errored, both
    corrupted provenance): `origin_handoff` used to get bound into `title`
    (the from-scratch author path's field) instead of passed through as
    `origin_handoff`; `origin_session` was unpacked into a local and then
    NEVER placed into `params` at all, so the caller-supplied session was
    silently discarded and the op always fell back to self-resolving its own
    live session id instead.

    THIRD-GENERATION defect fixed here (2026-07-27 follow-up,
    author-fork-seam-repair spinoff): a stamp-mode failure from the op
    (e.g. `handoff_path not found on disk`, `escapes state/handoffs/`, a
    lock timeout, an I/O error -- any of `_handle_stamp`'s `_err(...)`
    returns) used to be swallowed here. `_invoke_op_in_process` returns
    the op's error dict as an ordinary return value, never an exception,
    so a failed stamp result flowed straight back to
    `apply_base.execute_directives` as `detail` -- which only treats a
    RAISED exception as failure (see its own docstring/loop: `results.append(...)`
    and `landed.append(directive_id)` run unconditionally after a
    non-raising `handler(...)` call). The whole `apply()` run then reported
    `APPLY_EXIT_OK` and a `commit_sha`, with the target handoff carrying
    ZERO `origin_*` fields and no visible signal anywhere. This mirrors
    `_dispatch_handoff_supersede_predecessor`'s own FAIL POSTURE above
    (`superseded is False` raises `RuntimeError`) -- same convention
    applied here: a stamp result whose `status` is not `"ok"` raises
    instead of returning normally, so `apply_base.execute_directives`
    reports `APPLY_EXIT_PARTIAL_MUTATION` and the failure surfaces to the
    operator rather than hiding behind a green `apply()` exit."""
    if len(args) != 6:
        raise ValueError(
            f"_dispatch_handoff_author_fork expects exactly 6 positional args "
            f"(origin_handoff, origin_handoff_id, origin_session, origin_plan_id, "
            f"origin_goal_id, handoff_path) but got {len(args)}: {args!r} -- "
            "_build_directives's d3 emission and this unpack must change together"
        )
    (
        origin_handoff,
        origin_handoff_id,
        origin_session,
        origin_plan_id,
        origin_goal_id_joined,
        handoff_path,
    ) = args
    origin_goal_id = [g for g in origin_goal_id_joined.split(";") if g] or None
    params = {
        "handoff_path": handoff_path,
        "origin_handoff": origin_handoff or None,
        "origin_handoff_id": origin_handoff_id or None,
        "origin_session": origin_session or None,
        "origin_plan_id": origin_plan_id or None,
        "origin_goal_id": origin_goal_id,
    }
    result = _invoke_op_in_process("handoff.author_fork", params, repo_root)
    if result.get("status") != "ok":
        raise RuntimeError(
            "handoff.author_fork (stamp mode) failed to stamp origin_* "
            f"provenance onto {handoff_path!r} (status={result.get('status')!r}, "
            f"exit_code={result.get('exit_code')!r}, error={result.get('error')!r}) "
            "-- aborting this mint rather than reporting success with unstamped "
            "provenance"
        )
    degraded = result.get("degraded")
    if degraded:
        # A degrade still reports status:"ok" (see _handle_stamp's own
        # docstring -- ambiguity in stamp mode DEGRADES to null rather than
        # aborting), so the RuntimeError branch above never fires for it.
        # Left at that, the only trace was `degraded` nested two levels
        # inside `result["result"]` -- invisible to any operator not reading
        # the full JSON report by hand. Surfaced at top level of THIS
        # directive's own returned dict (same place `cli`/`args`/`result`
        # already live, so `report["results"][i]["detail"]["degraded"]` is a
        # direct read, not a nested dig) and printed to stderr, matching
        # this module's existing stderr-for-non-fatal-advisory convention
        # (`_usage`, the malformed-`--decisions`-JSON and unrecognized-
        # argument prints in `main_apply`). Review: code-reviewer (P1) --
        # `degraded` had no non-test consumer anywhere in the tree.
        # The engine's own `reason` string (which
        # already distinguishes `below-threshold` "nothing scored high
        # enough" from `too-close` "a genuine tie", per
        # match_core.ResolutionReason) is surfaced directly rather than
        # re-derived here as a re-asserted "ambiguous match" label -- the
        # printer must not claim a judgment call happened when it didn't.
        print(
            f"baton-assemble apply: handoff.author_fork (stamp mode) degraded "
            f"{len(degraded)} field(s) to null on {handoff_path!r} -- "
            + "; ".join(f"{d.get('field')}: {d.get('reason')}" for d in degraded)
            + " (disambiguation candidates in the full report)",
            file=sys.stderr,
        )
    return {
        "cli": "handoff.author_fork",
        "args": args,
        "result": result,
        "degraded": degraded or None,
    }


def _ledger_claim_record(predecessor_path: str, repo_root: Path) -> Optional[dict[str, str]]:
    """The durable, PREDECESSOR-SIDE claim record for `predecessor_path`, read
    off the branch-independent claim ledger
    (`<session hub>/handoff-claims/<basename>/`), or None
    when no such record exists.

    This is a SECOND, independent evidence source for DR-242's "was this baton
    ever claimed?" question, and it is emphatically NOT the successor-named-child
    evidence DR-242 § 2 forbids: the ledger entry is written only by
    `coordinator_core.session.claims.claim_artifact` at the instant a session
    takes the baton, names the baton by its own basename, and knows nothing
    about any successor. It is also the SAME ledger `_resolve_held_handoff_for_
    session` reads to NAME this predecessor in the first place -- so consulting
    it here closes a split-brain in which the resolver and the DR-242 gate read
    two different halves of one claim.

    Delegates to `coordinator_core.claim_state.resolve_historical_claim`
    (2026-08-07, claim-state-ledger-first-authoritative-read plan, C1) -- this
    function's own ledger-only read was the reference implementation that
    module's accessors were generalized FROM; the shared core now lives there
    and this is the sole remaining call site re-shaped around its return.

    WHY THE LIVENESS-FREE ACCESSOR AND NOT `resolve_claim_state`. The two answer
    different questions, and the C1 re-shape initially bound this call site to
    the wrong one. `resolve_claim_state` answers "who holds this baton NOW", so
    it gates the ledger record on `cs_claim_holder_live` and a dead holder
    correctly degrades to "no ledger claim" -- correct for pickup-eligibility,
    ownership, and reaping, and wrong here. DR-242's question at this gate is
    retrospective: "was this baton ever claimed", where the holder's liveness is
    irrelevant, because the ONLY predecessor that ever reaches a supersede is one
    a session claimed, worked, and finished with. Gating on liveness therefore
    made the reconcile unreachable in exactly the incident
    `_reconcile_claim_from_ledger` exists to fix -- the ledger held the claim, the
    holder had exited, and d6 degraded `predecessor-not-claimed-or-shipped`
    anyway. `handoff_archive_transition._attribute_claim_holder` -- the writer on
    the far side of this same supersede -- already reads the ledger liveness-free
    for the identical reason; see `_supersede_continued`'s "Superseding is
    retrospective" paragraph. This is not a weakening of the liveness gate: that
    gate stays untouched for every decision it belongs to.

    Negative-spec: does NOT consult the frontmatter mirror. This function's
    contract is ledger-only -- the mirror is precisely the half d6's own gate has
    already read and found empty, so re-reading it here would answer nothing.

    REACHABILITY (2026-08-13, code-review Slice-3 P2 follow-up) -- the prose
    invariant above ("the only predecessor that ever reaches a supersede is
    one a session claimed, worked, and exited") is now STRUCTURALLY
    enforced, not merely asserted, and this paragraph names the enforcing
    mechanism rather than re-asserting the prose.

    The reviewer's concern was: a predecessor whose true ledger holder is a
    DIFFERENT session that is STILL LIVE reaches this liveness-free read via
    `resolve_lineage`'s `kind="handoff"` explicit-`artifact_path` route (the
    `is_own_handoff_record` branch sets `lineage["predecessor"]` to whatever
    path the caller supplies, UNCONDITIONALLY -- unlike the empty-
    `artifact_path` self-resolution path, `_resolve_held_handoff_for_
    session`, which filters to the caller's own ledger entries). That route
    genuinely reaches `_dispatch_handoff_supersede_predecessor` with a
    foreign predecessor path -- but verified BY EXECUTION (two probes, not
    inference; see this module's own test coverage in
    `coordinator_core/baton_assemble/tests/test_ledger_claim_record_liveness.py`),
    it does NOT reach past this function's caller into the liveness-free
    read for a genuinely-live different holder: `_dispatch_handoff_
    supersede_predecessor`'s own DR-242 gate (`archival.
    claimed_or_shipped_at_path`) is checked FIRST and already consults
    `claim_state.resolve_claim_state` -- the LIVENESS-GATED sibling accessor
    (`cs_claim_holder_live`) -- which reports a live ledger claim as
    claimed-or-shipped on its own, before `_reconcile_claim_from_ledger`
    (and therefore this liveness-free function) is ever called at all. Probe
    1 (a ledger record for a non-existent, hence naturally-dead, session id)
    reached this function and reconciled, matching the documented dead-
    holder incident. Probe 2 -- the identical fixture with
    `coordinator_core.session.liveness.claim_holder_live` forced to report
    the SAME record's holder as live -- found `claimed_or_shipped_at_path`
    already `True` before `_reconcile_claim_from_ledger` was ever reached;
    this function's own print statement never fired, and the op composed
    directly off the DR-242 gate's own live-claim read, never touching this
    liveness-free accessor. The enforcing mechanism this paragraph names is
    therefore `_dispatch_handoff_supersede_predecessor`'s ORDERING: DR-242's
    gate always runs first, and it is liveness-aware; this liveness-free
    accessor is reachable ONLY on the branch where that gate already found
    no live claim -- structurally the same "claimed, worked, exited" shape
    the retired prose asserted, now enforced by that gate's own call order
    rather than merely believed.
    """
    from coordinator_core.claim_state import resolve_historical_claim

    record = resolve_historical_claim(Path(predecessor_path), repo_root=repo_root)
    if record is None:
        return None
    session_id, claimed_at = record
    return {
        "session_id": session_id,
        "claimed_at": claimed_at
        or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _reconcile_claim_from_ledger(
    predecessor_path: str, repo_root: Path
) -> tuple[bool, str | None]:
    """Re-stamps a predecessor's claim frontmatter FROM the durable claim ledger
    when the two have desynchronized, and reports whether the record now
    satisfies DR-242. Returns `(satisfied, rejection_error)`: `rejection_error`
    is `None` unless the frontmatter re-stamp itself was attempted and refused
    by schema validation, in which case it carries the op's own `error` text so
    the caller can attribute the refusal correctly instead of folding it into
    the genuine never-claimed case. `(False, None)` leaves d6's refusal exactly
    as it was. When the re-stamp was attempted and refused but the op returned
    no `error` text, `rejection_error` is `""` (empty string), not `None` --
    deliberate: the caller's `is not None` test must still route to the
    validation-rejected path, not fold this case into the never-claimed one.

    THE DEFECT THIS CLOSES (live repro, agent-klabauter 2026-08-07). The claim
    ledger lives under `.git/` -- branch-independent and shared by every
    worktree -- while its frontmatter mirror (`status: claimed` / `claimed_by` /
    `claimed_at`) is a TRACKED FILE, and therefore branch-dependent. A session
    claimed a baton on branch `two-tier-engine-root` (commit 11fe08d51 stamped
    the frontmatter); the tree was later on `main`, which never carried that
    commit, so the on-disk record read `status: open` / `ready_to_fire` with no
    claim fields while the ledger still held the claim. `brief()` resolved the
    predecessor FROM the ledger and armed d6; d6's DR-242 gate then read the
    frontmatter half and declined `predecessor-not-claimed-or-shipped`. Net
    effect: a fully-worked baton left advertising `pickup_ready: true`, with the
    manual `handoff-archive-transition supersede` route refusing for the same
    reason, so the only remaining remedy was hand-editing frontmatter -- exactly
    the undischarged rule this repo's north star forbids.

    WHY THIS IS NOT A WEAKENING OF DR-242, and why it is not a `--force`. No
    evidence is invented and no operator assertion is accepted: the claim is
    re-derived from a durable artifact that records the claim event itself, and
    the re-stamp is delegated to the existing single writer for that transition
    (`handoff.transition` verb="claim"), never hand-rolled here. If the ledger
    holds nothing, this returns False and the refusal stands verbatim -- an
    unclaimed predecessor is still never superseded, by this path or any other.
    The op's own choke point (`handoff_archive_transition`'s supersede block)
    re-reads the frontmatter afterwards and is deliberately left untouched, so
    the reconcile has to genuinely succeed to change any outcome.
    """
    record = _ledger_claim_record(predecessor_path, repo_root)
    if record is None:
        return False, None

    from coordinator_core.archival import claimed_or_shipped_at_path

    result = _invoke_op_in_process(
        "handoff.transition",
        {
            "verb": "claim",
            "handoff_path": predecessor_path,
            "session_id": record["session_id"],
            "at": record["claimed_at"],
        },
        repo_root,
    )
    if result.get("exit_code") != 0:
        error_text = result.get("error")
        print(
            "baton-assemble apply: handoff.supersede_predecessor -- the durable "
            f"claim ledger holds a claim on {predecessor_path!r} (session "
            f"{record['session_id']}) but the frontmatter re-stamp failed "
            f"({error_text!r}); DR-242's refusal stands.",
            file=sys.stderr,
        )
        return False, str(error_text) if error_text is not None else ""
    if not claimed_or_shipped_at_path(str(repo_root / predecessor_path)):
        return False, None
    print(
        "baton-assemble apply: handoff.supersede_predecessor reconciled "
        f"{predecessor_path!r} from the durable claim ledger -- its frontmatter "
        "carried no claim (a branch that never received the claiming commit, or "
        f"a discarded working-tree edit) while the ledger recorded session "
        f"{record['session_id']} holding it since "
        f"{timestamps.with_age(record['claimed_at'])}. The "
        "claim was re-stamped from that record and the succession proceeds.",
        file=sys.stderr,
    )
    return True, None


#: `coordinator-doc-new.py` only ever writes this key when it received one or
#: more `--additional-predecessor` flags -- never on an ordinary single
#: continuation. Anchored to line-start so a body paragraph merely mentioning
#: the phrase (outside the frontmatter block this is matched against) cannot
#: false-positive.
_FM_ADDITIONAL_PREDECESSORS_RE = re.compile(r"^additional_predecessors:", re.MULTILINE)


def _continued_into_target_is_an_unresolved_fan_in_placeholder(
    repo_root: Path, continued_into: str
) -> bool:
    """P0 guard (b),
    state/bug-backlog/2026-08-31-pickup-after-a-close-supersedes-the-new-baton.yaml:
    a `continued_into` target that is BOTH still carrying an unreplaced
    `coordinator-doc-new` scaffold title/summary AND a multi-parent fan-in
    mint (`additional_predecessors:` present) can never be the record of
    anything a predecessor was superseded INTO -- it is not a successor, it
    is an empty stub nobody will ever return to finish (the filed
    incident's `#/second_instance`: `predecessor:`/`additional_predecessors:`
    fused two unrelated batons under a `title: "PLACEHOLDER --- replace with
    one-line handoff title"` successor, minted by `pickup_assemble.
    _unify_into_successor`'s own self-brief, which supplies no `--title` and
    hands control back to no one).

    SCOPED TO THE FAN-IN SHAPE, NOT PLACEHOLDER-TITLE ALONE. An ORDINARY
    single-predecessor `/handoff` ALSO mints its successor with the SAME
    default PLACEHOLDER title/summary -- d1 (the scaffold) and d6 (this
    supersede) land in the SAME `apply()` run, before the operator has had
    any chance to fill the title in. A bare placeholder-title check would
    refuse every legitimate `/handoff` continuation in existence
    (`test_predecessor_back_edge.py`'s real-`apply()` harness caught exactly
    this on first pass). What the incident actually names is a successor
    minted with NO OPERATOR ON THE OTHER END to ever replace the
    placeholder -- and `additional_predecessors:` (only ever written when
    `coordinator-doc-new.py` receives one or more `--additional-predecessor`
    flags, i.e. a genuine multi-baton fan-in, never on an ordinary single
    continuation) is the one on-disk fact that distinguishes the two: a
    C5-unification mint always carries it, an ordinary continuation never
    does.

    Mirrors `coordinator-doc-new.py`'s own `_is_placeholder_title` predicate
    (anchored at the start, case-sensitive -- a legitimate title merely
    containing the word "placeholder" must not trip this) rather than
    importing it: that module is a CLI entry point outside this directive's
    dependency graph, and the predicate is one line, stable, and owned by
    that file's own docstring as the canonical definition this mirrors.

    FAIL-SAFE toward "not a placeholder": an unreadable file, absent
    frontmatter, or a missing `title` field answers False -- the same
    direction `_is_pristine_generator_scaffold` fails safe in, and for the
    same reason: this predicate gates a REFUSAL to write, and treating an
    unreadable target as a placeholder would refuse a supersede this
    directive has no evidence against.

    WHY NOT `_is_pristine_generator_scaffold` HERE, though it answers a
    neighbouring question. Its fail-safe direction is the same (every
    uncertainty answers False) but the SAFETY of that direction is a property
    of the gate, not of the predicate. It gates a DELETION, where False means
    "leave it on disk" and the unrecoverable direction is destroying operator
    content. This gates a REFUSAL TO WRITE, where False means "go ahead and
    stamp" -- so its uncertainty exits (unresolvable generator, a scaffolder
    that rejects its own recorded args, a `created:` date rolled past UTC
    midnight) would each silently write the corrupt `continued_into` this
    exists to prevent. A refusal gate wants a cheap total check; a deletion
    gate wants the expensive exact one. Reconciled with `agent-klabauter-67`,
    whose plan carries the opposite rule correctly for its own gate:
    `state/lessons/2026-08-31-a-fail-safe-direction-is-only-safe-for-o.yaml`.
    """
    if not continued_into:
        return False
    try:
        text = (repo_root / continued_into).read_text(encoding="utf-8")
    except OSError:
        return False
    split = split_frontmatter(text)
    if split is None:
        return False
    if not _FM_ADDITIONAL_PREDECESSORS_RE.search(split.fm_text):
        return False
    title = read_fm_field_unquoted(split.fm_text, "title")
    if title and title.startswith("PLACEHOLDER"):
        return True
    summary = read_fm_field_unquoted(split.fm_text, "summary")
    return bool(summary and summary.startswith("PLACEHOLDER"))


def _dispatch_handoff_supersede_predecessor(args: list[str], repo_root: Path) -> dict[str, Any]:
    """kind=handoff's d6 (2026-07-27, computed-skills-b4 plan C1 -- the
    push-side succession writer): the fix for a continuation baton's
    predecessor being left non-terminal forever. Stamps the PREDECESSOR
    status:claimed + deployment_state:continued + continued_into:<this
    successor> and archives it (git mv to archive/handoffs/YYYY-MM/ + commit),
    all in ONE call.

    ROUTED THROUGH `housekeeping.cycle`; rewire history is canonically stated
    in `coordinator_core/tests/test_housekeeping_is_the_one_job.py ::
    _PERMITTED_DIRECT_IMPORTERS`, and the rewire is the whole point of the
    change rather than a refactor. `handoff.archive_transition` is in
    `SUSPENDED_OPS`, so `get_op_handler` refused it before it was ever
    composed and this directive degraded on every single `/handoff` in the
    fleet -- every continuation baton's predecessor left non-terminal, which
    is the PM-quoted d6 outage. `housekeeping.cycle` is the live door over the
    same surviving compute: it reaches `handoff_archive_transition._handler`
    as a LIBRARY and returns that op's result verbatim under `transition`.
    Governing plan:
    `docs/plans/2026-08-27-one-corpus-read-or-the-housekeeping-job-dies-a-
    fourth-time.md`, chunk C5.

    args: [predecessor_path, continued_into, exclude_path] -- `continued_into`
    and `exclude_path` are the SAME value (this successor's own already-
    normalized artifact_path, per `_build_directives`'s d6 emission).

    `exclude_path` NO LONGER REACHES THE OP, and the reason it used to is gone
    rather than merely unused. It fed the live-children guard, which was deleted
    from all four of its sites on 2026-08-28 per the PM ruling that having a
    child says nothing about whether a handoff should be archived ("either a
    baton is used up or it's not"). The old hazard it defended -- the guard
    seeing this run's freshly-minted successor as the predecessor's own live
    child, retaining gracefully, and silently no-opping this entire directive --
    cannot occur, because nothing on this path asks about children any more.
    The third arg is still consumed HERE, by `_cleanup_successor`, which is why
    the emission shape is unchanged.

    FAIL POSTURE (do not key on the op's exit_code): the op returns
    exit_code:0 even on a graceful retain -- an unrelated live child, or an
    internal ownership-guard refusal during the shipped_in derivation --
    which is indistinguishable from "stamped and archived" by exit_code
    alone. This handler reads the op's own `superseded: bool` return
    instead. `superseded is False` raises, which
    `apply_base.execute_directives` reports as
    APPLY_EXIT_PARTIAL_MUTATION -- a half-applied succession (successor
    minted, predecessor left un-superseded) is the EXACT stranding defect
    this directive exists to eliminate, so it must never silently succeed.
    Also removes the successor artifact d1 already scaffolded earlier in
    THIS SAME run before raising -- narrowed 2026-07-30 to a successor that
    is still a PRISTINE generator scaffold, see `_cleanup_successor`'s own
    docstring for why an unconditional unlink here was break-class once a
    replay could hand this handler a file d1 did not write. This cleanup
    must stay here, inline,
    rather than deferring to `apply_base.execute_directives`'s own
    `compensators` seam (`_D1_COMPENSATORS`/`_compensate_d1_scaffold`
    above): that seam only runs AFTER a directive raises and
    `execute_directives` catches it, but THIS handler is the one doing the
    raising, so its own cleanup must run first, before the exception ever
    reaches that catch. (In practice `_compensate_d1_scaffold` would find
    nothing left to do here regardless -- this handler already deletes the
    file -- but that is incidental, not the reason this call stays inline.)
    A stranded, uncommitted successor file left on disk is itself the
    failure mode being guarded against here.

    Open upstream seam (do not resolve here): kind=spinoff's own
    artifact-authoring directive still dispatches to `handoff.author_fork`,
    which stamps `predecessor: none` on a fork's origin (see
    ops/handoff_author_fork.py:~212) -- this handler is a SIBLING to that
    one, gated on the opposite predicate (continuation, not fork), and
    asserts no supersession of it. The C0 agent-klabauter-em seam decision
    (dispatch/supersede/coexist between baton_assemble and author_fork) is
    still open and out of scope for this directive.

    DR-242 gate (`docs/decisions/DR-242-successor-named-child-is-not-evidence-
    of-succ.md`, § C5a of `docs/plans/2026-07-28-handoff-close-path-fail-
    loud.md`): before composing the op at all, checks
    `coordinator_core.archival.claimed_or_shipped_at_path` on
    `predecessor_path` -- this handler names its own successor as the
    predecessor's `continued_into`, which is exactly the successor-named-child
    evidence DR-242 forbids treating as sufficient on its own.

    THAT GATE DEGRADES; IT DOES NOT RAISE (2026-08-03 break-class fix, live
    repro below). It is a NOT-APPLICABLE, not a failure, and the distinction is
    the same "degrade, don't raise, on a genuinely not-applicable case"
    posture other dispatchers in this module draw: the op
    is never composed, so nothing is half-applied and the predecessor is left
    byte-identical. A predecessor that was never claimed or shipped is, per
    DR-242 itself, not in a succession relationship at all -- there is nothing
    to strand. The refusal's substance is unchanged (no unclaimed predecessor is
    ever superseded, by this path or any other); only its blast radius is.

    What makes softening THIS check safe is that it was never the load-bearing
    one: AC8 moved the gate down to the op's own choke point
    (`ops/handoff_archive_transition.py`'s `if mode == "supersede":` block,
    whose own comment names this handler as one of three wrapper-level checks
    "none of them a load-bearing choke point", kept as defense in depth). The
    check here is an early return that spares composing an op certain to
    refuse -- so it answers the same question the choke point does, and the
    only open question was what to do with the answer.

    Live repro (agent-klabauter, 2026-08-03, `/handoff` over a `status: open`
    predecessor): the gate raised, `_cleanup_successor` deleted the successor
    d1 had just minted, `_D1_COMPENSATORS` then ran, and the operator's report
    said `status: partial` with `compensation: [d5, d1] succeeded: true` -- a
    rollback that reported success for destroying the one irreversible artifact
    of the ceremony. Worse, the gate is DETERMINISTIC on the same inputs, so the
    sanctioned resume path (re-run the identical command) could never converge:
    every attempt minted and then deleted the same file. Under context pressure
    that is the exact save-state loss `/handoff` exists to prevent, traded for a
    succession edge that was never going to be written either way.

    The two paths below stay RAISES, and must: both are reached only after the
    op has actually been composed, where "the predecessor may be half-stamped"
    is live and `superseded is False` is the stranding defect this directive
    exists to eliminate.
    """
    predecessor_path, continued_into, exclude_path = (list(args) + ["", "", ""])[:3]

    def _cleanup_successor() -> None:
        """Removes the successor d1 scaffolded earlier in THIS run, before this
        handler raises -- but only when the file is still a pristine generator
        scaffold.

        The pristine gate is the SAME predicate `_compensate_d1_scaffold`
        consults (`_is_pristine_generator_scaffold`), composed rather than
        restated, and it closes a break-class hole this cleanup carried
        unconditionally: `--out` is not always a file this run created. On a
        replay it is the successor a PRIOR attempt scaffolded
        (`_resume_recorded_successor_path`), and since 2026-07-30 it may be an
        adopted prior attempt carrying real operator prose
        (`_adopt_prior_attempt_scaffold_path`, DR-242 Amendment A1) -- d1 is
        `already_satisfied` in both cases and never wrote the file at all.
        Unlinking it on any d6 failure (an unrelated live child, a lock
        timeout, an unexpected OSError) destroyed operator content this run had
        no claim to. A stranded PRISTINE scaffold is still cleaned up, which is
        what this cleanup was written for.
        """
        # The literal "handoff" here is intentional,
        # not a divergence from `_compensate_d1_scaffold`'s `--type`-routed
        # doc_type lookup: this handler (d6) is reachable ONLY for
        # kind="handoff" today (`_build_directives` never emits d6 for
        # kind=spinoff -- see resolve_lineage's own "kind=spinoff has no
        # predecessor and therefore never resumes" comment), so there is no
        # other doc_type this call could ever see. If d6 is ever generalized
        # to a non-handoff kind (the open C0 agent-klabauter-em seam decision noted
        # above), this hardcode must be routed through the same `--type`-flag
        # lookup `_compensate_d1_scaffold` already uses, or it will silently
        # diverge between the two compensator call sites for what should be
        # the same predicate.
        if exclude_path and _is_pristine_generator_scaffold(
            repo_root / exclude_path, "handoff"
        ):
            successor_abs = repo_root / exclude_path
            try:
                successor_abs.unlink()
            except FileNotFoundError:
                pass

    if _continued_into_target_is_an_unresolved_fan_in_placeholder(repo_root, continued_into):
        print(
            "baton-assemble apply: handoff.supersede_predecessor degraded -- "
            f"{continued_into!r} is a multi-parent fan-in mint still carrying "
            f"an unreplaced PLACEHOLDER title/summary, so it cannot be the "
            f"record of anything: refusing to stamp {predecessor_path!r} "
            "continued_into it. The predecessor was left exactly as it was; "
            "replace the successor's title/summary, then re-run via "
            "`handoff.transition` verb=supersede (the predecessor must be "
            "claimed first) if this unification is genuine.",
            file=sys.stderr,
        )
        return {
            "cli": "handoff.supersede_predecessor",
            "args": args,
            "result": None,
            "degraded": {
                "reason": "continued-into-target-is-placeholder",
                "predecessor": predecessor_path,
                "continued_into": continued_into,
            },
        }

    from coordinator_core.archival import claimed_or_shipped_at_path

    reconcile_error: str | None = None
    if not claimed_or_shipped_at_path(str(repo_root / predecessor_path)):
        reconciled, reconcile_error = _reconcile_claim_from_ledger(
            predecessor_path, repo_root
        )
    else:
        reconciled = True
    if not reconciled and reconcile_error is not None:
        print(
            # One fact, stated once, per
            # docs/wiki/guard-messaging.md § Register: this predecessor WAS
            # claimed, and the frontmatter re-stamp was refused by validation.
            "baton-assemble apply: handoff.supersede_predecessor degraded -- "
            f"{predecessor_path!r} was claimed per the durable claim ledger, "
            f"but its frontmatter re-stamp was refused by schema validation "
            f"({reconcile_error!r}); DR-242's refusal stands.",
            file=sys.stderr,
        )
        return {
            "cli": "handoff.supersede_predecessor",
            "args": args,
            "result": None,
            "degraded": {
                "reason": "predecessor-claim-restamp-validation-rejected",
                "predecessor": predecessor_path,
                "error": reconcile_error,
            },
        }
    # `reconciled` is deliberately NOT branched on any more. It used to gate an
    # unconditional degrade here, before the op was ever composed -- the
    # coordinator-content-repo defect. The decision belongs to
    # `handoff_archive_transition`'s `mode == "supersede"` block, which is the
    # load-bearing choke point; this site is defense in depth.
    # `_reconcile_claim_from_ledger` above still runs for its own sake.
    #
    # Negative-spec: do NOT reintroduce a successor-side pre-filter here. The
    # obvious one -- "skip composing unless the successor is itself
    # claimed_or_shipped" -- reproduces the bug exactly, because a successor d1
    # minted seconds ago is `status: open` by construction.

    # invariant: this gate never unlinks the successor; filling it is the operator's.
    unfilled = _successor_unfilled_reasons(repo_root, continued_into)
    if unfilled:
        resume = (
            f"fill {continued_into}, then re-run baton-assemble apply on the same "
            "spec; its replay resumes at d6 and composes the supersede"
        )
        print(
            "baton-assemble apply: handoff.supersede_predecessor degraded -- "
            f"successor {continued_into!r} is not filled ({'; '.join(unfilled)}); "
            f"{predecessor_path!r} was left exactly as it was. {resume}.",
            file=sys.stderr,
        )
        return {
            "cli": "handoff.supersede_predecessor",
            "args": args,
            "result": None,
            "degraded": {
                "reason": "successor-fill-owed",
                "predecessor": predecessor_path,
                "continued_into": continued_into,
                "unfilled": unfilled,
                "next": resume,
            },
        }
    successor_commit_sha = _commit_filled_successor_before_the_edge(
        repo_root, continued_into
    )

    # 2026-07-27 review fix (Finding 2): the successor-cleanup below must
    # fire on ANY failure to compose this op -- including an exception
    # raised out of _invoke_op_in_process itself (e.g. an unexpected OSError,
    # a lock timeout not already converted to a dict return), not only the
    # deliberate `superseded is False` return path. Without this try/except,
    # an exception here leaves the already-scaffolded successor stranded on
    # disk, contradicting this handler's own docstring claim ("Also removes
    # the successor artifact ... before raising").
    from coordinator_core.op_budget_suspension import OpSuspendedError
    from coordinator_core.ops.handoff_archive_transition import (
        _APPLY_MINTED_SUCCESSOR,
    )

    # The attested succession (DR-242 Amendment A2 section 7.3), set here and
    # nowhere else. It is a process-local ContextVar rather than an op parameter
    # BECAUSE a parameter is forgeable: `housekeeping.cycle` forwards
    # `params["transition"]` verbatim into the same handler, so any caller of
    # `python -m coordinator_core.invoke housekeeping.cycle` could have typed the
    # flag themselves. Confirmed by probe 2026-09-12, not assumed. A separate
    # process reads `None` here and the door stays shut.
    #
    # The value is the successor PATH, not a bare True, so the op can require it
    # to equal the `continued_into` being stamped -- an attestation that cannot
    # be redirected to a different successor even in-process.
    #
    # `continued_into` is `exclude_path`, which `_build_directives`'s d6 emission
    # sets to `lineage["output_path"]` -- the same value d1's `--out` target used
    # this run, whether a fresh mint, a replay resumption, or a DR-242 A1
    # adoption. That is what makes this an engine fact rather than an assertion.
    attestation_token = _APPLY_MINTED_SUCCESSOR.set(continued_into)
    try:
        housekeeping = _invoke_op_in_process(
            "housekeeping.cycle",
            {
                # The corpus legs are deliberately OFF. This directive runs
                # inside `apply()`'s transaction, mid-`/handoff`, and its remit
                # is one succession -- not a fleet-wide close pass and not a
                # 150-move archival commit landing on the operator's tree while
                # they are minting a baton. `close: False` and `cap: 1` reduce
                # `handoff.housekeeping` to its step-0 transition plus a scan
                # that can file at most the predecessor this call just made
                # terminal. The ceremony occasions the PM named -- pickup,
                # workday/workstream start and complete -- are where the full
                # sweep runs.
                "close": False,
                "cap": 1,
                "transition": {
                    "handoff_path": predecessor_path,
                    "mode": "supersede",
                    # `continued_into` stays repo-relative: it is FRONTMATTER,
                    # contractually repo-relative, and an absolute value there
                    # would author a machine-specific edge.
                    "continued_into": continued_into,
                },
            },
            repo_root,
        )
        # `handoff.housekeeping` returns the transition op's own dict verbatim,
        # unmodified -- this handler's fail posture below reads `superseded` off
        # it, and re-shaping the envelope anywhere in between would silently
        # break that predicate.
        result = housekeeping.get("transition") or {}
        if housekeeping.get("exit_code") != 0 and not result:
            raise RuntimeError(
                "handoff.housekeeping refused before the transition ran "
                f"({housekeeping.get('error')!r})"
            )
    except OpSuspendedError as exc:
        # `get_op_handler` refuses BEFORE the op is composed, so the predecessor
        # is byte-identical and nothing is half-applied -- the same
        # not-applicable shape the DR-242 gate above degrades on, reached by a
        # different door. Raising here would re-open the 2026-08-03 live repro
        # this handler's own docstring records: a DETERMINISTIC pre-composition
        # refusal that deletes the successor d1 just minted, so the sanctioned
        # resume path (re-run the identical command) can never converge and
        # every `/handoff` in the repo loses its one irreversible artifact.
        print(
            "baton-assemble apply: handoff.supersede_predecessor degraded -- "
            f"handoff.housekeeping is off ({exc}). The successor was "
            "minted and every other directive in this run proceeded normally; "
            f"{predecessor_path!r} was left exactly as it was. Re-run via "
            "`handoff.transition` verb=supersede directly (bypasses "
            "housekeeping.cycle; the predecessor must be claimed first) to "
            f"stamp deployment_state: continued with continued_into: "
            f"{continued_into!r} and archive it.",
            file=sys.stderr,
        )
        return {
            "cli": "handoff.supersede_predecessor",
            "args": args,
            "result": None,
            "degraded": {
                "reason": "housekeeping-off",
                "predecessor": predecessor_path,
                "continued_into": continued_into,
                "error": str(exc),
            },
            **({"successor_commit_sha": successor_commit_sha} if successor_commit_sha else {}),
        }
    except Exception:
        _cleanup_successor()
        raise
    finally:
        # Reset on EVERY exit, success or raise: the attestation is scoped to
        # this one composition and must not outlive it for anything else this
        # process goes on to do.
        _APPLY_MINTED_SUCCESSOR.reset(attestation_token)

    if not result.get("superseded"):
        # Two shapes hide behind `superseded is False`, and only one of them
        # is safe to raise on. `handoff_archive_transition.py`'s own
        # `mode == "supersede"` gate declines BEFORE any mutation -- DR-242,
        # the closed-baton gate, and (2026-09-12, DR-242 Amendment A2 section
        # 7.3) the attested-succession admission check -- and every one of
        # those refusals shares the SAME `_err` prefix
        # (`"mode='supersede' refused: "`), the choke point's own load-bearing
        # discriminator. A refusal with that prefix is the not-applicable
        # shape the 2026-08-03 break-class fix already degrades the
        # deterministic-DR-242-gate case on (see this handler's own
        # docstring, "THAT GATE DEGRADES; IT DOES NOT RAISE") -- generalized
        # here because the op's own gate, not this wrapper's pre-check, is
        # now the one that actually declines an unadmitted attestation.
        # `_cleanup_successor` must NOT fire on this branch: nothing was
        # mutated, and a successor this run itself minted must not be
        # deleted over a refusal that leaves the predecessor byte-identical.
        # Anything else reaching this point ran PAST the choke point (the
        # predecessor may be half-stamped) and stays a raise, unchanged.
        # Keyed on the op's own STRUCTURED flag, not on its prose. An earlier
        # cut matched `refusal_text.startswith("mode='supersede' refused:")`,
        # which made a reworded refusal message silently flip this branch back
        # into the raise below -- and that raise runs `_cleanup_successor`,
        # deleting the successor this run just minted (the 2026-08-03
        # break-class incident, verbatim). Guard text is the op's to word; a
        # cross-module predicate may not depend on how it is worded.
        refusal_text = result.get("error") or ""
        if result.get("choke_point_refusal"):
            print(
                "baton-assemble apply: handoff.supersede_predecessor degraded -- "
                f"the op's own choke point declined {predecessor_path!r} before "
                f"any mutation ({refusal_text!r}). The successor was minted and "
                "every other directive in this run proceeded normally; the "
                "predecessor was left exactly as it was.",
                file=sys.stderr,
            )
            return {
                "cli": "handoff.supersede_predecessor",
                "args": args,
                "result": None,
                "degraded": {
                    "reason": "predecessor-not-claimed-or-shipped",
                    "predecessor": predecessor_path,
                    "error": refusal_text,
                },
                **({"successor_commit_sha": successor_commit_sha} if successor_commit_sha else {}),
            }
        _cleanup_successor()
        raise RuntimeError(
            "handoff.housekeeping's supersede transition did not supersede "
            f"{predecessor_path!r} (superseded=False; exit_code="
            f"{result.get('exit_code')!r}, retained={result.get('retained')!r}, "
            f"retain_reason={result.get('retain_reason')!r}, "
            f"error={result.get('error')!r}) -- aborting this mint rather than "
            "leaving a half-applied succession"
        )
    detail: dict[str, Any] = {
        "cli": "handoff.supersede_predecessor",
        "args": args,
        "result": result,
    }
    if successor_commit_sha:
        detail["successor_commit_sha"] = successor_commit_sha
    return detail


def _successor_unfilled_reasons(repo_root: Path, successor_rel: str) -> list[str]:
    """Why `successor_rel` is not a filled successor: absent, unreadable, or
    still the raw scaffold. Empty means filled. Unlike `_unfilled_scaffold_
    reasons`, an absent or unreadable file is reported, not waved through."""
    if not successor_rel:
        return ["no successor path"]
    path = Path(successor_rel)
    if not path.is_absolute():
        path = repo_root / path
    try:
        path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ["successor file is absent or unreadable"]
    return _unfilled_scaffold_reasons(repo_root, successor_rel)


def _d6_successor_commit_sha(report: dict[str, Any]) -> Optional[str]:
    """The sha d6 committed the filled successor under, when d6 committed it
    ahead of the predecessor edge so `apply()`'s own commit found nothing."""
    for result in report.get("results", []) or []:
        detail = result.get("detail") or {}
        if detail.get("cli") == "handoff.supersede_predecessor" and detail.get(
            "successor_commit_sha"
        ):
            return detail["successor_commit_sha"]
    return None


def _commit_filled_successor_before_the_edge(repo_root: Path, successor_rel: str) -> Optional[str]:
    """Commits a filled successor that is untracked or dirty at HEAD, so the
    predecessor-edge commit that follows has it as an ancestor. Returns the new
    sha, or None when nothing needed committing."""
    status = _run_git(
        ["status", "--porcelain", "--untracked-files=all", "--", successor_rel], repo_root
    )
    if status.returncode != 0 or not status.stdout.strip():
        return None
    try:
        return apply_base.scoped_commit(
            repo_root,
            successor_rel,
            _compute_commit_message(
                "handoff", Path(successor_rel).name, ["filled successor ahead of its predecessor edge"]
            ),
            _run_git,
        )
    except Exception:
        try:
            _run_git(["reset", "--", successor_rel], repo_root)
        except Exception:
            pass
        raise


def _dispatch_baton_stamp_carried_ids(args: list[str], repo_root: Path) -> dict[str, Any]:
    """d1's replay-only fallback (C3, plan 2026-08-19-unified-baton-inherits-
    every-parents-material). `_build_directives`'s d1 is `already_satisfied`
    (skipped) on a replay whose `--out` target already exists on disk -- see
    that function's own comment for why -- so the `--deliverable-ids`/
    `--plan-ids` flags it would otherwise have passed to `coordinator-doc-new`
    never reach an argv, and this run's resolved union is silently dropped.
    This directive is the idempotent, frontmatter-only stamp that closes that
    gap WITHOUT re-running d1 (an unconditional overwrite that would destroy
    the existing successor's content) and WITHOUT a `yaml.safe_load`/
    `yaml.dump` round-trip (which would reflow every unrelated key).

    ALSO the SOLE writer of `governing_plan` on every mint, clean or replayed (R5,
    2026-08-21, rebuild-the-three-ceremony-assemblers plan C5, via
    `_build_directives`'s own `d1c` directive) -- unlike `deliverable_ids`/
    `plan_ids`, `governing_plan` is never one of `coordinator-doc-new`'s flags at
    all (that CLI is out of this chunk's `writes:` scope), so there is no
    "d1's own flags would otherwise have carried it" case for this field to
    fall back from; this directive is simply where it is written, always.
    `--governing-plan=<path>` is a SCALAR flag (at most one occurrence takes
    effect), not a repeated plural carrier like the two above.

    Args shape mirrors d1's own: `--file <path>` (required) plus zero or more
    repeated `--deliverable-ids=<id>` / `--plan-ids=<id>` flags, plus an
    optional scalar `--governing-plan=<path>` -- the same
    flag names `_build_directives` already builds for d1, so `_build_directives`
    can hand this directive the identical per-id loop output.

    ANCHORED INSERT ONLY. Appends each present key (`deliverable_ids`,
    `plan_ids`) at the end of the frontmatter block via
    `insert_fm_field_raw(fm, key, raw_block, after_key=None)` -- never anchored
    to a sibling nested-block key, because `insert_fm_field_raw`'s anchor regex
    matches only the ANCHOR's own key line (`^key:$`), and anchoring a second
    insert to an already-inserted BLOCK key (e.g. `deliverable_ids`) would land
    the second key's line inside the first key's own sequence, not after it.
    Anchoring to a single-line sibling key would be safe but is unnecessary
    here: append-at-end matches `coordinator-doc-new.py`'s own emission order
    (`deliverable_ids`/`plan_ids` land near the end of its scaffolded frontmatter,
    see `coordinator-doc-new.py` lines ~2011-2019).

    MEASURED: `insert_fm_field_raw` composes `f'{key}: {raw_value}'`; a
    block-sequence `raw_value` (leading `\\n`) therefore lands as `key: \\n`
    -- a trailing space before the newline. Stripped below via a single
    literal replace, and never reintroduced.

    IDEMPOTENCY: `read_fm_nested_field` (not `read_fm_field`, which returns
    `''` for a block sequence -- a silent wrong answer) reads the key's
    current on-disk entries; equal to this run's resolved union means no
    write at all (mutate returns `old_text` unchanged, so `locked_rmw` skips
    the write entirely -- no mtime churn on a converged replay). A present
    key whose entries do NOT match this run's resolved union raises
    (surfaced as `RuntimeError`) rather than silently overwriting one
    real recorded union with a different one -- the same conflict posture
    `handoff.archive_transition`'s supersede mutate closure takes on
    `continued_into`.

    PLAN_IDS THRESHOLD (DR-346 §5 Correction, C3 2026-08-21): `plan_ids`
    entries below the 2-distinct-id fan-in threshold are dropped before this
    function's own body ever runs -- see the guard immediately preceding
    `mutate`'s definition. That guard is this writer's half of "one
    contract"; `sizing_disposition.cited_plan_fks` no longer reads `plan_ids`
    as a citation at all (the read half), so the two writers of this field
    (this one and `resolve_lineage`'s `_ordered_unique`) may now disagree on
    ORDERING/DEDUPE nuance without corrupting anything downstream -- neither
    result is ever read as a plan FK.
    """
    from coordinator_core.frontmatter.primitives import (
        insert_fm_field,
        insert_fm_field_raw,
        read_fm_field_unquoted,
        read_fm_nested_field,
        rebuild,
        split_frontmatter,
    )
    from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw

    file_rel: Optional[str] = None
    deliverable_ids: list[str] = []
    plan_ids: list[str] = []
    carried_items: list[dict[str, Any]] = []
    governing_plan: Optional[str] = None
    sizing_object: Optional[str] = None
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--file":
            file_rel = args[i + 1] if i + 1 < len(args) else None
            i += 2
            continue
        if arg.startswith("--deliverable-ids="):
            deliverable_ids.append(arg.split("=", 1)[1])
        elif arg.startswith("--plan-ids="):
            plan_ids.append(arg.split("=", 1)[1])
        elif arg.startswith("--carried-items="):
            import json as _json

            carried_items.append(_json.loads(arg.split("=", 1)[1]))
        elif arg.startswith("--governing-plan="):
            # R5 (2026-08-21, rebuild-the-three-ceremony-assemblers plan C5):
            # a SCALAR carrier, unlike `--deliverable-ids`/`--plan-ids`
            # (repeatable, plural) -- the baton's own plan path, stamped once
            # at mint and carried across the successor hop by
            # `resolve_lineage`'s own carry logic (`baton_assemble/
            # __init__.py`), never re-derived here.
            governing_plan = arg.split("=", 1)[1]
        elif arg.startswith("--sizing-object="):
            # 2026-09-04: the same SCALAR shape as `--governing-plan`, added
            # because `coordinator-doc-new`'s own `--sizing-object` flag is
            # plan/roadmap-baton only and a spinoff therefore had no writer
            # for the field -- see `_build_directives`'s d1c emission.
            sizing_object = arg.split("=", 1)[1]
        i += 1

    if not file_rel:
        raise RuntimeError("baton-stamp-carried-ids: --file is required")

    target = Path(file_rel)
    target_abs = target if target.is_absolute() else repo_root / target

    def _quote(value: str) -> str:
        # Matches `coordinator-doc-new.py`'s own always-double-quote
        # convention for these two fields (`memo_compose._yaml_quote`'s
        # shape) -- so a replay-stamped entry is not visually distinguishable
        # from one d1 authored directly.
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'

    # DR-346 §5 (Correction paragraph): `plan_ids` is a FAN-IN AUDIT list, not
    # a plan FK -- `resolve_lineage`'s own writer (`_ordered_unique` in
    # `baton_assemble/__init__.py`) enforces a >=2-distinct-id threshold and
    # emits `None` (no field at all) below it, precisely so a single citation
    # never masquerades as a fan-in. This handler is a SECOND writer for the
    # same field, reachable on its own (any caller may pass `--plan-ids=`
    # directly, not only via the lineage-derived args `_build_directives`
    # happens to build today) -- so it must enforce the identical threshold
    # itself rather than trust the caller already applied it. Measured
    # 2026-08-21: this was the live gap -- 4 of 797 records carry a
    # single-item `plan_ids`, a shape `_ordered_unique` can never produce,
    # because this handler applied no threshold at all. Below 2 distinct
    # ids, `plan_ids` is dropped entirely (not written), matching
    # `_ordered_unique`'s own `None`-below-threshold contract exactly --
    # `deliverable_ids` is UNCHANGED here; only `plan_ids` carries the DR-346
    # citation defect.
    if len(dict.fromkeys(plan_ids)) < 2:
        plan_ids = []

    _state: dict[str, Any] = {"stamped": []}

    def mutate(old_text: str) -> str:
        _state["stamped"] = []
        split = split_frontmatter(old_text)
        if split is None:
            raise MutateAbort(
                f"baton-stamp-carried-ids: no parseable YAML frontmatter in {target_abs}"
            )
        fm = split.fm_text
        for key, values in (("deliverable_ids", deliverable_ids), ("plan_ids", plan_ids)):
            if not values:
                continue
            existing_block = read_fm_nested_field(fm, key)
            if existing_block is not None:
                import yaml as _yaml

                parsed = _yaml.safe_load(f"{key}:\n{existing_block}") or {}
                existing_entries = list(parsed.get(key) or [])
                if existing_entries == list(values):
                    continue
                raise MutateAbort(
                    f"baton-stamp-carried-ids: {target_abs} already carries "
                    f"{key}={existing_entries!r}, which does not match this "
                    f"run's resolved union {list(values)!r} -- refusing to "
                    "silently overwrite; resolve by hand"
                )
            raw_block = "\n" + "\n".join(f"  - {_quote(v)}" for v in values)
            fm = insert_fm_field_raw(fm, key, raw_block, after_key=None)
            # Strip the trailing space `insert_fm_field_raw` leaves after the
            # key name on a block-sequence insert -- see this function's
            # MEASURED docstring note.
            fm = fm.replace(f"{key}: \n", f"{key}:\n", 1)
            _state["stamped"].append(key)

        if carried_items:
            # Mismatch note (2026-08-30, review-integrator): a baton stamped
            # BEFORE the `blocked`-visibility fix (union computed carried-only)
            # and replayed AFTER it (union now carried+blocked) legitimately
            # hits the `existing_entries != carried_items` branch below and
            # refuses -- this is correct, not a regression, and must be
            # resolved by hand rather than silently re-stamped.
            import yaml as _yaml

            existing_block = read_fm_nested_field(fm, "carried_items")
            if existing_block is not None:
                parsed = _yaml.safe_load(f"carried_items:\n{existing_block}") or {}
                existing_entries = list(parsed.get("carried_items") or [])
                if existing_entries == carried_items:
                    pass
                else:
                    raise MutateAbort(
                        f"baton-stamp-carried-ids: {target_abs} already carries "
                        f"carried_items={existing_entries!r}, which does not match "
                        f"this run's resolved union {carried_items!r} -- refusing "
                        "to silently overwrite; resolve by hand"
                    )
            else:
                _ci_lines: list[str] = []
                for _item in carried_items:
                    _ci_lines.append(f"  - carry_id: {_quote(_item['carry_id'])}")
                    _ci_lines.append(f"    description: {_quote(_item['description'])}")
                    _ci_lines.append(f"    disposition: {_quote(_item['disposition'])}")
                    if _item.get("disposition_detail"):
                        _ci_lines.append(
                            f"    disposition_detail: {_quote(_item['disposition_detail'])}"
                        )
                    if _item.get("first_seen_handoff_id"):
                        _ci_lines.append(
                            "    first_seen_handoff_id: "
                            f"{_quote(_item['first_seen_handoff_id'])}"
                        )
                raw_block = "\n" + "\n".join(_ci_lines)
                fm = insert_fm_field_raw(fm, "carried_items", raw_block, after_key=None)
                fm = fm.replace("carried_items: \n", "carried_items:\n", 1)
                _state["stamped"].append("carried_items")

        # R5 governing_plan -- a SCALAR stamp, not a block sequence, so it takes
        # `insert_fm_field`'s own quoting/anchoring (never the raw block path
        # the plural carriers above use) and its own idempotency check: an
        # existing value equal to this run's resolved value is a no-op; a
        # differing existing value raises rather than silently overwriting a
        # recorded carry with a different one -- same conflict posture as
        # the plural carriers.
        if governing_plan:
            existing_governing_plan = read_fm_field_unquoted(fm, "governing_plan")
            if existing_governing_plan is not None:
                if existing_governing_plan != governing_plan:
                    raise MutateAbort(
                        f"baton-stamp-carried-ids: {target_abs} already carries "
                        f"governing_plan={existing_governing_plan!r}, which does not match "
                        f"this run's resolved value {governing_plan!r} -- refusing to "
                        "silently overwrite; resolve by hand"
                    )
            else:
                fm = insert_fm_field(fm, "governing_plan", governing_plan)
                _state["stamped"].append("governing_plan")

        # sizing_object -- byte-for-byte the same scalar posture as
        # governing_plan directly above: equal existing value is a no-op, a
        # differing one raises rather than overwriting a recorded citation.
        if sizing_object:
            existing_sizing_object = read_fm_field_unquoted(fm, "sizing_object")
            if existing_sizing_object is not None:
                if existing_sizing_object != sizing_object:
                    raise MutateAbort(
                        f"baton-stamp-carried-ids: {target_abs} already carries "
                        f"sizing_object={existing_sizing_object!r}, which does not match "
                        f"this run's resolved value {sizing_object!r} -- refusing to "
                        "silently overwrite; resolve by hand"
                    )
            else:
                fm = insert_fm_field(fm, "sizing_object", sizing_object)
                _state["stamped"].append("sizing_object")

        if not _state["stamped"]:
            return old_text
        return rebuild(split, fm)

    try:
        locked_rmw(target_abs, mutate, repo_root=repo_root)
    except FileNotFoundError:
        raise RuntimeError(f"baton-stamp-carried-ids: file not found: {target_abs}")
    except LockTimeout as exc:
        raise RuntimeError(
            f"baton-stamp-carried-ids: timed out waiting for file lock on {target_abs}: {exc}"
        )
    except MutateAbort as exc:
        raise RuntimeError(str(exc)) from exc

    return {"cli": "baton-stamp-carried-ids", "args": args, "stamped": _state["stamped"]}


_OPEN_TASKS_SECTION_RE = re.compile(r"^## Open tasks[ \t]*\n.*?(?=^## |\Z)", re.DOTALL | re.MULTILINE)


def _dispatch_baton_stamp_task_list(args: list[str], repo_root: Path) -> dict[str, Any]:
    """d1t: write the session's open harness tasks as a `## Open tasks` body section.

    Body-only edit (frontmatter content untouched; a CRLF file is rewritten LF throughout,
    because split_frontmatter normalises line endings). No open tasks, an unreadable store or
    a session with no task dir stamps nothing and still succeeds. A section whose
    `yaml tasks` block already reads back equal is not rewritten.
    """
    from coordinator_core import task_carry
    from coordinator_core.frontmatter.primitives import split_frontmatter
    from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw

    file_rel: Optional[str] = None
    session_id: Optional[str] = None
    i = 0
    while i < len(args):
        if args[i] == "--file":
            file_rel = args[i + 1] if i + 1 < len(args) else None
            i += 2
            continue
        if args[i] == "--session-id":
            session_id = args[i + 1] if i + 1 < len(args) else None
            i += 2
            continue
        i += 1
    if not file_rel:
        raise RuntimeError("baton-stamp-task-list: --file is required")

    try:
        tasks = task_carry.read_open_tasks(session_id or "")
    except Exception:  # noqa: BLE001 -- an unreadable store must never refuse a handoff
        tasks = []
    result: dict[str, Any] = {
        "cli": "baton-stamp-task-list",
        "args": args,
        "stamped": False,
        "count": len(tasks),
    }
    if not tasks:
        return result

    target = Path(file_rel)
    target_abs = target if target.is_absolute() else repo_root / target
    section = task_carry.render_tasks_section(tasks)
    state: dict[str, bool] = {"stamped": False}

    def mutate(old_text: str) -> str:
        state["stamped"] = False
        split = split_frontmatter(old_text)
        if split is None:
            raise MutateAbort(f"baton-stamp-task-list: no parseable YAML frontmatter in {target_abs}")
        body = split.body_with_leading_newline
        if not old_text.endswith(body):
            old_text = old_text.replace("\r\n", "\n")
        head = old_text[: len(old_text) - len(body)]
        existing = _OPEN_TASKS_SECTION_RE.search(body)
        if existing is not None:
            if task_carry.parse_tasks_block(existing.group(0)) == tasks:
                return old_text
            new_body = body[: existing.start()] + section + "\n" + body[existing.end():].lstrip("\n")
            new_body = new_body.rstrip("\n") + "\n"
        else:
            new_body = body.rstrip("\n") + "\n\n" + section
        state["stamped"] = True
        return head + new_body

    try:
        locked_rmw(target_abs, mutate, repo_root=repo_root)
    except FileNotFoundError:
        raise RuntimeError(f"baton-stamp-task-list: file not found: {target_abs}")
    except LockTimeout as exc:
        raise RuntimeError(f"baton-stamp-task-list: timed out waiting for file lock on {target_abs}: {exc}")
    except MutateAbort as exc:
        raise RuntimeError(str(exc)) from exc
    result["stamped"] = state["stamped"]
    return result


#: C5 discriminator decision (docs/plans/2026-08-19-directives-name-an-op-not-
#: a-cli.md § C5 / § The discriminator for the mixed end state) -- checked
#: live against `coordinator_core.authz.registration_quad._live_registry()`
#: this chunk, and confirmed rather than re-derived (the plan's own body
#: names this as measured finding of record):
#:
#:   handoff.stamp_phase           -> REGISTERED op -- migrates (op-named)
#:   handoff.author_fork           -> REGISTERED op -- migrates (op-named)
#:   handoff.supersede_predecessor -> NOT REGISTERED -- stays cli-named
#:
#: The other four verbs (`coordinator-doc-new`, `lint-frontmatter`,
#: `session-claim-cli`, `handoff-carry-gate`) are genuinely external-program /
#: non-op shapes (each spawns its own `bin/` CLI, or -- `handoff-carry-gate`
#: -- calls a deliberately-unregistered in-process function) and stay
#: cli-named; none is on `docs/reference/shell-out-carve-outs.md` or a
#: `CONSUMES_MANIFEST` because none needed to be -- they were never op-shaped
#: names to begin with. No new op is minted to force a migration (out of
#: scope by name).
#:
#: MIGRATION MECHANICS: this dict's SHAPE does not change -- both a `cli`-
#: resolved and an `op`-resolved directive share the one closed table below,
#: since `apply_base.resolve_cli`/`resolve_op` both do a plain `dict.get` on
#: it. What changes is which KEY a directive carries into
#: `apply_base.execute_directives` (`"cli"` vs `"op"`), decided by
#: `_migrate_op_named_directives` below -- deliberately NOT by editing
#: `_build_directives` in `baton_assemble/__init__.py` (out of this chunk's
#: `writes:` scope, and the BREAK-CLASS emission-position constraint forbids
#: touching where/how a directive is EMITTED). `_migrate_op_named_directives`
#: rewrites the two migrated verbs' `"cli"` key to `"op"` on the directive
#: list `apply()` already reads out of `brief()`'s decision object, changing
#: only how each verb RESOLVES.
#:
#: THE closed dispatch table -- every key is a literal string written here
#: by hand; this dict is never mutated at runtime and never consulted via
#: anything but a plain `dict.get`/`in` on a `directives[].cli`/`directives[].op`
#: value.
_CLI_DISPATCH: dict[str, Callable[[list[str], Path], dict[str, Any]]] = {
    "coordinator-doc-new": _dispatch_coordinator_doc_new,
    "lint-frontmatter": _dispatch_lint_frontmatter,
    "session-claim-cli": _dispatch_session_claim_cli,
    "handoff.stamp_phase": _dispatch_handoff_stamp_phase,
    "handoff.author_fork": _dispatch_handoff_author_fork,
    "handoff.supersede_predecessor": _dispatch_handoff_supersede_predecessor,
    "handoff-carry-gate": _dispatch_handoff_carry_gate,
    "baton-stamp-carried-ids": _dispatch_baton_stamp_carried_ids,
    "baton-stamp-task-list": _dispatch_baton_stamp_task_list,
}

#: The op-named subset of `_CLI_DISPATCH` per the C5 discriminator decision
#: above -- the SAME two names `ASSEMBLER_DISPATCHABLE["baton_assemble"]`
#: allowlists (coordinator_core/authz/dispatchable.py). Kept as one literal
#: frozenset, hand-written, so `_migrate_op_named_directives` and the authz
#: allowlist can never silently diverge on which verbs are op-named -- a test
#: pins the two against each other (see
#: baton_assemble/tests/test_apply_op_dispatch.py).
_OP_MIGRATED_VERBS: frozenset[str] = frozenset({
    "handoff.stamp_phase",
    "handoff.author_fork",
})


def _migrate_op_named_directives(
    directives: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Rewrites each directive whose `cli` name is in `_OP_MIGRATED_VERBS` to
    carry an `op` key instead (same value, same `args`) -- the one seam this
    chunk uses to migrate a verb from `cli`-named to `op`-named WITHOUT
    editing `_build_directives` (see the C5 discriminator comment above
    `_CLI_DISPATCH`). Every other directive passes through unchanged.

    Returns a NEW list of NEW dicts for any directive it rewrites -- never
    mutates a directive dict `brief()`'s decision object still owns, since
    that object may be read again by this same `apply()` call (e.g. the
    malformed-envelope fallback reads `artifact_meta`/`lineage_meta` off the
    same `decision` mapping `directives` was pulled from)."""
    migrated: list[dict[str, Any]] = []
    for directive in directives:
        cli_name = directive.get("cli")
        if cli_name in _OP_MIGRATED_VERBS:
            rewritten = dict(directive)
            rewritten["op"] = rewritten.pop("cli")
            migrated.append(rewritten)
        else:
            migrated.append(directive)
    return migrated


def _resolve_cli(cli_name: str) -> Callable[[list[str], Path], dict[str, Any]]:
    return apply_base.resolve_cli(_CLI_DISPATCH, cli_name)


#: doc_type (d1's own `--type=<kind>` token, i.e. `baton_assemble.KINDS`) ->
#: the name of the scaffolder function inside `coordinator-doc-new` that
#: renders it. A closed literal table, written by hand: the value is looked up
#: with `getattr` on the loaded generator module, so a caller-derived string
#: must never reach it (same discipline `_CLI_DISPATCH` above holds for `cli`
#: names). Only the two kinds `_build_directives` can emit d1 for are listed;
#: an unlisted doc_type makes `_is_pristine_generator_scaffold` decline.
_GENERATOR_SCAFFOLDERS: dict[str, str] = {
    "handoff": "_scaffold_handoff",
    "spinoff": "_scaffold_spinoff",
}

#: The generator's scaffolder parameters, paired with the frontmatter field each
#: one round-trips through. Read in this direction ONLY -- from a rendered
#: scaffold back to the arguments that produced it -- so that
#: `_is_pristine_generator_scaffold` can re-render without re-deriving what a
#: template looks like. Every entry is a field the scaffolder itself emits
#: verbatim from its own parameter; `created` is deliberately absent (the
#: scaffolder reads `_today()` internally rather than taking it as a parameter,
#: which is what makes a scaffold minted before a UTC midnight roll decline).
_SCAFFOLD_PARAM_FIELDS: tuple[tuple[str, str], ...] = (
    ("title", "title"),
    ("branch", "branch"),
    ("deliverable_id", "deliverable_id"),
    ("initiative", "initiative"),
    ("handoff_id", "handoff_id"),
    ("origin_handoff_id", "origin_handoff_id"),
    ("predecessor", "predecessor"),
    ("predecessor_id", "predecessor_id"),
    ("category", "category"),
)

#: `deliverable_id`/`initiative` are D9 present-as-null in the generator's own
#: emission (`_yaml_quote(x) if x else "null"`), so the literal `null` read back
#: off a pristine scaffold means "this parameter was None", not "this parameter
#: was the string 'null'". Inverting that is the one place this module has to
#: know an emission convention, and it is the generator's own documented one.
_SCAFFOLD_NULL_SENTINELS = frozenset({"null", "~", ""})

_DOC_NEW_MODULE: dict[str, Any] = {}


def _resolve_agent_klabauter_bin() -> Path:
    """`agent_klabauter_bin` for the generator-load seam below -- the SAME
    `resolve_operator_config()` key `_dispatch_coordinator_doc_new` spawns
    `coordinator-doc-new` out of, so the module the pristine-scaffold predicate
    re-renders through and the CLI d1 actually ran are the same file by
    construction, not by coincidence.

    Extracted as its own function purely so the resolution is one named seam a
    test can pin (this suite quarantines HOME, which makes the real
    `resolve_operator_config()` fail loud by design) -- it is NOT a fallback
    ladder, and it must never grow one: an unresolvable settings-home raises,
    and every caller of `_is_pristine_generator_scaffold` treats that as
    "generator unavailable, decline to delete".
    """
    from coordinator_core.resolution.facade import resolve_operator_config

    return Path(resolve_operator_config()["agent_klabauter_bin"])


_BY_PATH_LOAD_LOCK = threading.Lock()


def exec_module_with_own_dir_on_path(loader: Any, module: Any, script_dir: str) -> None:
    """Runs `loader.exec_module(module)` with *script_dir* on `sys.path`, then
    restores `sys.path` to what it was.

    Exists because a bin CLI loaded BY PATH does not get the one thing a
    direct-script invocation gives it for free. `coordinator/bin/lib/
    __init__.py` is the single sys.path bootstrap for that tree and its own
    negative-spec names the contract: "the CLI path resolves `lib` because a
    script's own directory is `sys.path[0]`". `exec_module` on a file path
    contributes NOTHING to sys.path, so a bare `import lib` in the loaded
    script instead bound CPython's own `<prefix>/lib` directory as a NAMESPACE
    package (`lib.__file__ is None`) -- the import SUCCEEDED, the bootstrap
    never ran, and the next line died on `ModuleNotFoundError: No module named
    'memo_compose'`.

    Removal is BY VALUE under a module-level lock, never `pop(0)`. This engine
    runs warm inside a server shared by ~50 concurrent sessions, where
    mutating interpreter global state is a named hazard: an unrelated
    `sys.path` insert landing between this function's own insert and its
    restore makes an index-based pop remove someone else's entry and leak this
    one for the life of the process. The lock also collapses the
    check-then-act window two concurrent first-callers would otherwise share.

    Negative-spec: does NOT populate any module cache and does NOT swallow the
    loader's exceptions -- both belong to the caller, which knows what it is
    loading and what a failed load means for it.
    """
    with _BY_PATH_LOAD_LOCK:
        added = script_dir not in sys.path
        if added:
            sys.path.insert(0, script_dir)
        try:
            loader.exec_module(module)
        finally:
            if added and script_dir in sys.path:
                sys.path.remove(script_dir)


def _load_doc_new_module() -> Any:
    """Loads `coordinator-doc-new` as a module (cached for this process) so its
    scaffolder functions can be CALLED rather than re-implemented.

    Resolved through `resolve_operator_config()["agent_klabauter_bin"]` -- the SAME
    resolution `_dispatch_coordinator_doc_new` above uses to spawn it, so the
    module this compensator reasons about and the CLI d1 actually ran can never
    be two different files. `SourceFileLoader` is passed explicitly because the
    script is extensionless and `spec_from_file_location` cannot infer a source
    loader from a suffixless path (the identical fix
    `workstream_complete.apply._load_cli_module` carries; the module is
    registered in `sys.modules` before `exec_module` for the same
    dataclass-forward-ref reason documented there).

    Preceded by `ensure_bin_lib_bound(script_path.parent)`: when `agent_klabauter_bin`
    names this engine's own bin, that call durably binds it and this
    function's own transient insert below is a no-op redundancy; when
    `agent_klabauter_bin` names another clone, the durable bind is a no-op and this
    function's transient insert is that clone's own path -- both cases are
    covered, never just one.

    The check-cache/register/exec sequence runs under `module_load_lock.
    held_during_load(module_name)` so a second concurrent caller (warm engine,
    shared threads) blocks on the first's `exec_module` rather than racing it
    over the same `sys.modules[module_name]` slot -- see that module's
    docstring for the half-executed-module hazard this closes.

    Negative-spec: does NOT spawn a subprocess, does NOT call the generator's
    `main()`, and does NOT write anything -- only the pure scaffolder functions
    named in `_GENERATOR_SCAFFOLDERS` are ever invoked off the loaded module.
    """
    cached = _DOC_NEW_MODULE.get("module")
    if cached is not None:
        return cached

    import importlib.machinery
    import importlib.util

    script_path = _resolve_agent_klabauter_bin() / "coordinator-doc-new.py"
    module_name = "_baton_assemble_coordinator_doc_new"
    with held_during_load(module_name):
        cached = _DOC_NEW_MODULE.get("module")
        if cached is not None:
            return cached
        loader = importlib.machinery.SourceFileLoader(module_name, str(script_path))
        spec = importlib.util.spec_from_file_location(module_name, script_path, loader=loader)
        if spec is None or spec.loader is None:
            raise ImportError(f"baton_assemble.apply: could not load {script_path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        ensure_bin_lib_bound(str(script_path.parent))
        try:
            exec_module_with_own_dir_on_path(spec.loader, module, str(script_path.parent))
        except BaseException:
            sys.modules.pop(module_name, None)
            raise
        _DOC_NEW_MODULE["module"] = module
        return module


def _render_pristine_scaffold(doc_type: str, fm_text: str) -> Optional[str]:
    """Re-renders what `coordinator-doc-new --type=<doc_type>` WOULD have
    written for a file whose frontmatter is `fm_text`, by calling the
    generator's own scaffolder with the parameter values read back off that
    frontmatter. Returns `None` when the render is not obtainable.

    Why this composes rather than duplicates. The generator's scaffold output is
    a pure function of its scaffolder parameters plus `_today()` -- no hidden
    state, no I/O (see `coordinator/bin/coordinator-doc-new.py`'s
    `_scaffold_handoff`/`_scaffold_spinoff`). Every one of those parameters is
    emitted verbatim into a field of the very frontmatter it produces, so a
    PRISTINE scaffold carries, on its own face, the complete argument vector
    that generated it. Reading that vector back and re-invoking the SAME
    function is therefore a total, exact reproduction -- not a heuristic, and
    not a second definition of "what a template looks like". The template's one
    definition stays in the generator; this function only inverts the argument
    binding.

    The trailing-newline top-up mirrors the generator's own write site
    (`fh.write(content)` then one `"\\n"` if absent) rather than assuming the
    scaffolder's return value is already newline-terminated.

    Negative-spec:
      - Does NOT record, cache, or persist the rendered text anywhere. The
        resume model forbids a second source of truth (see this module's
        docstring, RESUME MODEL); the render is recomputed from the file and the
        generator on every call and thrown away.
      - Does NOT infer any parameter the frontmatter does not carry, and does
        NOT normalize/repair a value on the way back in -- an absent field maps
        to `None` (the scaffolder's own omit-when-absent convention), never to a
        guess.
      - Does NOT compare anything. Callers do the comparison; this function's
        one job is the render.
    """
    scaffolder_name = _GENERATOR_SCAFFOLDERS.get(doc_type)
    if scaffolder_name is None:
        return None
    module = _load_doc_new_module()
    scaffolder = getattr(module, scaffolder_name, None)
    if scaffolder is None:
        return None

    import inspect

    accepted = inspect.signature(scaffolder).parameters
    kwargs: dict[str, Any] = {}
    for param, field in _SCAFFOLD_PARAM_FIELDS:
        if param not in accepted:
            # e.g. `_scaffold_spinoff` takes no `predecessor` -- it emits
            # `predecessor: none` unconditionally, so the field is not an
            # inverted parameter there.
            continue
        value = read_fm_field_unquoted(fm_text, field)
        if value is not None:
            value = value.strip()
        if value is None or value in _SCAFFOLD_NULL_SENTINELS:
            value = None
        kwargs[param] = value
    if kwargs.get("title") is None or kwargs.get("branch") is None:
        # Both are required positional parameters with no default and no
        # omit-when-absent convention; a file missing either is not a scaffold
        # this function can reproduce.
        return None

    rendered = scaffolder(**kwargs)
    if not isinstance(rendered, str):
        return None
    if not rendered.endswith("\n"):
        rendered += "\n"
    return rendered


def _is_pristine_generator_scaffold(target: Path, doc_type: str) -> bool:
    """Does `target` carry NOTHING beyond what the scaffold generator itself
    produced? True only when the file is byte-identical to a re-render of
    `coordinator-doc-new`'s own template for the same doc-type and the same
    argument vector the file itself records.

    This replaces the predicate this module shipped with on 2026-07-29, which
    asked a DIFFERENT question: whether the file still carried both of
    `coordinator-doc-new`'s no-`--title` template defaults (`title` prefixed
    `"PLACEHOLDER"`, `handoff_id` containing `"placeholder"`). That used "a
    title was supplied" as a proxy for "the operator has content worth
    protecting", and the two are not the same fact -- supplying `--title` alone
    flipped a scaffold to operator-customized and made it survive even when the
    operator had written nothing at all. A titled-but-otherwise-untouched
    scaffold has nothing to protect.

    FAIL-SAFE, in one direction only: every uncertainty answers False (do not
    delete). Unreadable file, absent/malformed frontmatter, a doc_type outside
    `_GENERATOR_SCAFFOLDERS`, an unresolvable/unloadable generator, a scaffolder
    that refuses its own arguments (`_scaffold_handoff` calls `sys.exit(1)` for
    `predecessor_id` without `predecessor`, and `_validate_category` exits on an
    off-enum category -- hence the `SystemExit` catch, which must NOT be allowed
    to tear down the caller), or a `created:` date that has since rolled past
    UTC midnight all decline. Destroying operator content is the unrecoverable
    direction; a surviving orphan file is not -- and since 2026-07-29 an orphan
    is additionally recoverable, because the re-run ADOPTS it (see
    `_adopt_prior_attempt_scaffold_path` and DR-242 Amendment A1).

    2026-07-30 observability fix (review: code-reviewer, Finding 2): the
    "generator unavailable" decline (`_load_doc_new_module` raising
    `FileNotFoundError`/`OSError` off a missing script, `ImportError` off a
    malformed spec, or `resolve_operator_config` raising `OperatorConfigError`
    off a corrupt settings-home) stays a SILENT decline, same as `SystemExit`
    -- these are the two expected-refusal shapes named above. Anything else
    (an `AttributeError`/`TypeError` from a signature/field drift between this
    module's own `_SCAFFOLD_PARAM_FIELDS` and the generator's real scaffolder
    parameters, for instance) is a defect in the predicate itself, not a
    legitimate decline, and was previously indistinguishable from the expected
    cases -- a broken predicate could silently self-disable forever, orphans
    accumulating with nothing in logs pointing at why. That class is now
    printed to stderr (this module's existing stderr-for-non-fatal-advisory
    convention, see `_dispatch_handoff_author_fork`'s degrade prints) naming
    the file and the exception, and STILL declines -- the fail-safe direction is unchanged,
    only its silence for the unexpected case is removed.

    Negative-spec: does NOT read, write, or consult any sidecar, hash file, or
    run-state -- the entire input is `target`'s own bytes plus the generator.
    """
    try:
        text = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    split = split_frontmatter(text)
    if split is None:
        return False

    from coordinator_core.resolution.facade import OperatorConfigError

    try:
        rendered = _render_pristine_scaffold(doc_type, split.fm_text)
    except SystemExit:
        return False
    except (ImportError, OSError, OperatorConfigError):
        # Generator unavailable -- `_load_doc_new_module` raising on a missing
        # script or malformed spec, or `resolve_operator_config` raising on a
        # corrupt settings-home. Expected decline, stays silent (see docstring
        # 2026-07-30 note above).
        return False
    except Exception as exc:
        print(
            f"baton-assemble apply: _is_pristine_generator_scaffold declined "
            f"on {target} -- predicate raised {exc!r}, which is NOT one of "
            "the expected refusal shapes (scaffolder SystemExit, generator "
            "unavailable) -- treat this as a likely bug in the predicate "
            "itself, not a legitimate decline. Declining to delete regardless.",
            file=sys.stderr,
        )
        return False
    return rendered is not None and rendered == text


def _d1_doc_type(directive: dict[str, Any]) -> Optional[str]:
    """The `--type=<kind>` token off a d1 directive's own args -- the doc_type
    d1 asked the generator for, never a re-derivation from the file's `kind:`
    field."""
    return next(
        (
            arg[len("--type="):]
            for arg in directive.get("args", []) or []
            if isinstance(arg, str) and arg.startswith("--type=")
        ),
        None,
    )


def _compensate_d1_scaffold(
    directive: dict[str, Any], repo_root: Path, detail: Optional[dict[str, Any]]
) -> None:
    """Compensator for kind=handoff/spinoff's d1 (`coordinator-doc-new`),
    registered into `apply_base.execute_directives`'s optional
    `compensators` seam via `_D1_COMPENSATORS` below. Runs ONLY when d1
    landed THIS run and a LATER directive then failed
    (`APPLY_EXIT_PARTIAL_MUTATION`) -- deletes the scaffold d1 minted this
    run, closing the gap `_degrade_placeholder_scaffold_after_partial_
    failure` (2026-07-29, retired by this same fix) only partly closed: that
    function flipped a stranded scaffold's `pickup_ready` to `false` but
    left the empty file itself on disk forever, one per failed run (a fresh
    `_compute_fresh_output_path` HHMMSS-disambiguated path each time, since a
    re-run never reuses a prior failed run's path). This compensator instead
    removes the file outright when it can PROVE the file is this run's own,
    never-populated scaffold.

    Guards (all required):
      - d1's own `args` must carry a `--out=<path>` token (the fresh path
        `_build_directives` computed for THIS run's scaffold) -- absent it,
        there is nothing to resolve and this is a no-op.
      - d1's own `args` must carry a `--type=<kind>` token, so the re-render
        below asks the generator for the SAME doc-type d1 did.
      - The file must be a PRISTINE generator scaffold --
        `_is_pristine_generator_scaffold`, i.e. byte-identical to a re-render
        of `coordinator-doc-new`'s own template for the argument vector the
        file itself records. A file carrying anything the generator did not
        write (edited body, replaced summary, added field) is real operator
        work and is left on disk untouched.

        Replaces (2026-07-30) the two-marker placeholder check this
        compensator shipped with: `title` prefixed `"PLACEHOLDER"` AND
        `handoff_id` containing `"placeholder"`, which are the generator's
        no-`--title` defaults. That predicate treated "a title was supplied"
        as a proxy for "there is content worth protecting" -- so
        `--title` ALONE made an otherwise-untouched scaffold survive, which
        was most of the pre-d6 orphan edge
        (`_adopt_prior_attempt_scaffold_path` handles what remains).
      - Deletion is a plain `Path.unlink()` -- never `git rm`, never an
        index touch: this run's `_scoped_commit` never ran (partial-
        mutation exits skip it), so the file was never staged or committed
        in the first place.

    Best-effort: any failure reading/parsing the file (missing, malformed
    frontmatter, I/O error) is a silent no-op, matching the retired flip's
    own posture -- this runs as a REACTION to an already-failed run, and
    `apply_base.execute_directives`'s own compensator try/except additionally
    catches and records anything this function itself raises, so it never
    masks the original partial-mutation error either way.
    """
    out_path = next(
        (
            arg[len("--out="):]
            for arg in directive.get("args", []) or []
            if isinstance(arg, str) and arg.startswith("--out=")
        ),
        None,
    )
    if not out_path:
        return
    doc_type = _d1_doc_type(directive)
    if not doc_type:
        return
    target = repo_root / out_path
    if not target.is_file():
        return
    if not _is_pristine_generator_scaffold(target, doc_type):
        return
    target.unlink()


def _stamp_plan_owner_back_edge(repo_root: Path) -> None:
    """R5 reverse edge (2026-08-21, rebuild-the-three-ceremony-assemblers plan
    C6): the PLAN records which baton currently owns it, stamped at the
    baton-claims-plan moment -- this module's own `session_claims.claim_plan`
    call site (the only place `apply.py` itself claims a plan).

    Reuses `_resolve_held_handoff_for_session` (the SAME resolver
    `commit_ledger/resolve_owner.py` reuses for exactly this "which baton
    does the current session hold" question) rather than trusting a
    directive-supplied path -- do not invent a second resolution mechanism.
    A standalone session (no held claim) has no baton to name as owner and
    is a silent no-op, matching `resolve_owner_handoff_id`'s own
    zero-held-claims posture.

    The held baton's OWN `governing_plan` field (C5's forward edge, already
    stamped at mint) names which plan this reverse edge targets -- read, not
    re-derived. A baton holding no `governing_plan` has no plan to stamp an
    owner onto and is a silent no-op.

    KEY NAME `claimed_by_handoff` (repo-relative POSIX path to the owning
    baton) -- distinct from the existing handoff-side `claimed_by` (a
    SESSION id, per handoff.schema.json), which this is not: this is a
    baton-to-baton back-edge stored on the PLAN, not a session identity.
    `plan.schema.json` carries no top-level `additionalProperties: false`
    (verified), so a record carrying this field before any schema entry
    lands validates rather than failing, the same read-before-schema safety
    C6's own `governing_plan` schema backfill documents.

    CONTESTED-OWNERSHIP QUESTION: CLOSED (predecessor handoff's own
    "Contested-plan behaviour" section, ratified by the PM) --
    detect-and-warn, non-blocking, no claim protocol. A plan already naming
    a DIFFERENT owning baton is overwritten (last-writer-wins) after a
    stderr warning; it is never a raise. This is the deliberate opposite of
    `_dispatch_baton_stamp_carried_ids`'s own `governing_plan` conflict
    posture (which raises) -- that guards a single baton's own plan link
    from silently changing; this guards nothing but records recency, by
    design.

    Best-effort, matching this module's other compensator/claim-adjacent
    posture: any failure resolving the held baton, reading its frontmatter,
    or writing the plan's frontmatter is swallowed here rather than raised
    -- this back-edge is an optimization for C10's later single-file read,
    never a load-bearing gate, and must never abort an otherwise-successful
    claim/reclaim over a missing or malformed plan file.
    """
    # Imports are hoisted ABOVE the try deliberately. Inside it, an ImportError would
    # reach `except (LockTimeout, MutateAbort, ...)` with those names unbound, and an
    # exception raised while EVALUATING an except clause propagates out of the whole try
    # statement -- the `except Exception` below would not catch it, so the handler that
    # guarantees "never aborts a claim" would be the thing aborting it.
    from coordinator_core.baton_assemble import _resolve_held_handoff_for_session
    from coordinator_core.frontmatter.primitives import (
        insert_fm_field,
        split_frontmatter,
        rebuild,
    )
    from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw

    try:
        primary, _additional, _degraded = _resolve_held_handoff_for_session(
            repo_root, allow_standalone=True
        )
        if not primary:
            return

        held_abs = repo_root / primary if not Path(primary).is_absolute() else Path(primary)
        if not held_abs.is_file():
            return
        held_fm_text = split_frontmatter(held_abs.read_text(encoding="utf-8"))
        if held_fm_text is None:
            return
        governing_plan = read_fm_field_unquoted(held_fm_text.fm_text, "governing_plan")
        if not governing_plan:
            return

        plan_abs = repo_root / governing_plan if not Path(governing_plan).is_absolute() else Path(governing_plan)
        if not plan_abs.is_file():
            return

        try:
            held_rel = held_abs.relative_to(repo_root).as_posix()
        except ValueError:
            held_rel = str(held_abs)

        def _mutate(old_text: str) -> str:
            split = split_frontmatter(old_text)
            if split is None:
                raise MutateAbort(f"plan-owner-stamp: no parseable YAML frontmatter in {plan_abs}")
            fm = split.fm_text
            existing_owner = read_fm_field_unquoted(fm, "claimed_by_handoff")
            if existing_owner == held_rel:
                return old_text
            if existing_owner:
                print(
                    f"baton-assemble apply: plan-owner-stamp -- {plan_abs} was owned by "
                    f"{existing_owner!r}, now claimed by {held_rel!r}. Last-writer-wins; "
                    "the outdated baton will warn on its own next read.",
                    file=sys.stderr,
                )
                import re as _re

                fm = _re.sub(r"(?m)^claimed_by_handoff:.*\n?", "", fm)
            fm = insert_fm_field(fm, "claimed_by_handoff", held_rel)
            return rebuild(split, fm)

        locked_rmw(plan_abs, _mutate, repo_root=repo_root)
    except (LockTimeout, MutateAbort, OSError, ValueError):
        return
    except Exception as exc:  # noqa: BLE001 -- best-effort back-edge, never blocks a claim
        # `plan_abs` is bound inside the try, so it is NOT referenced here: a failure
        # before that assignment would make this handler raise NameError, which is the
        # same defect the hoisted imports above exist to avoid.
        print(
            f"baton-assemble apply: plan-owner-stamp skipped: {exc}",
            file=sys.stderr,
        )
        return


def _compensate_d5_release_claim(
    directive: dict[str, Any], repo_root: Path, detail: Optional[dict[str, Any]]
) -> None:
    """Compensator for kind=handoff's d5 (`session-claim-cli release-artifact
    plan <slug>`), registered into `apply_base.execute_directives`'s optional
    `compensators` seam via `_D1_COMPENSATORS` below (C5, 2026-08-02 --
    docs/plans/2026-08-02-roadmap-baton-supersession-hazard.md, § F5). Runs
    ONLY when d5 landed THIS run (genuinely released the session's plan
    claim into the unversioned session hub
    (`session_hub_path.hub_for_common`) store, which `git revert` cannot restore) and a LATER directive then
    failed (`APPLY_EXIT_PARTIAL_MUTATION`) -- re-acquires the same plan claim
    so an aborted d6 does not leave the session's own execution lock
    stranded on top of a half-applied succession.

    EM RULING (option (a) of the plan's two offered shapes): a d5
    compensator here, rather than hoisting d6's gate evaluation ahead of
    d5's execution in `baton_assemble/__init__.py` (option (b)) -- that file
    is owned by peer chunks C3/C4 this same run, so option (a) keeps this
    fix disjoint from their edits. Satisfies AC6 ("d5's claim release is
    compensated on abort") on its own terms.

    SCOPE LIMIT (verified against `coordinator/bin/session-claim-cli` and
    `coordinator_core/session/claims.py`): `session-claim-cli` has NO
    reacquire/reclaim/restore verb. The only re-acquisition path is
    re-running `claim-artifact plan <stem>` / `claims.claim_plan`, and
    neither takes a session-id parameter -- they stamp the CURRENTLY
    RUNNING session's id via `core.resolve_session_id(cwd)`. Consequence:
    this compensator correctly restores ownership when running in the SAME
    session that released the claim (the normal abort case -- `apply()`
    always runs in-process in the session that dispatched it, and `plan` is
    the one claim class `claim_artifact` documents a same-session
    re-entrant branch for). It does NOT restore the ORIGINAL session's
    ownership on a cross-session replay. Do not read this as a general
    restore. After a completed `release-artifact` the claim dir is gone, so
    the re-claim's `os.mkdir` succeeds cleanly; liveness only enters on
    EEXIST, where `claim_artifact` evaluates the HOLDER's liveness, not the
    caller's.

    Guards (all required, mirroring `_compensate_d1_scaffold`'s own
    best-effort posture):
      - `directive["args"]` must be the 3-slot shape `_build_directives`
        emits for d5 (`["release-artifact", "plan", <slug>]`) -- anything
        else is not a directive this compensator can reason about, and it
        no-ops rather than guessing.
      - The slug is passed through `claims.claim_plan` unchanged; that
        function's own shape validation (bare basename, no path separator,
        no `.md` suffix) is the one authority on what a legal slug looks
        like, not re-derived here.

    Best-effort, matching `_compensate_d1_scaffold`'s own posture: a raise
    out of `claim_plan` (or an import failure) propagates to
    `apply_base.execute_directives`'s own compensator try/except, which
    records it under `report["compensation"]` and never lets it mask the
    original partial-mutation error.
    """
    args = directive.get("args") or []
    if len(args) != 3 or args[0] != "release-artifact" or args[1] != "plan":
        return
    slug = args[2]
    if not slug:
        return

    from coordinator_core.session import claims as session_claims

    session_claims.claim_plan(slug, cwd=str(repo_root))
    _stamp_plan_owner_back_edge(repo_root)


#: Registered into `apply_base.execute_directives`'s optional `compensators`
#: seam -- keyed by THIS module's own directive id (`"d1"`/`"d5"`), never a
#: `cli` name, since a `cli` (e.g. `coordinator-doc-new`) is shared across
#: directives whose compensation need differs by role in the envelope, not
#: by which CLI they happen to invoke.
_D1_COMPENSATORS: dict[str, Callable[[dict[str, Any], Path, Optional[dict[str, Any]]], None]] = {
    "d1": _compensate_d1_scaffold,
    "d5": _compensate_d5_release_claim,
}


def _execute_directives(
    directives: list[dict[str, Any]],
    judgment_points: list[dict[str, Any]],
    repo_root: Path,
    *,
    decisions: Optional[dict[str, Any]] = None,
    composition_budget: "Optional[apply_base.CompositionBudget]" = None,
) -> tuple[int, dict[str, Any]]:
    """Thin wrapper binding `apply_base.execute_directives`'s generic
    `dispatch_table` parameter to this module's own closed `_CLI_DISPATCH`,
    and its optional `compensators` parameter to `_D1_COMPENSATORS`.
    `composition_budget` passes straight through -- threaded in from
    `apply()`'s own construction so the budget's lifetime is the apply
    run's, not this wrapper's.

    `assembler_name="baton_assemble"` is passed unconditionally (C5) -- the
    identity `apply_base.resolve_op`/`assert_dispatchable` key
    `ASSEMBLER_DISPATCHABLE`'s default-deny lookup on for any directive
    `_migrate_op_named_directives` rewrote to carry an `op` key. Harmless for
    a run with no `op`-keyed directive at all (every `cli`-keyed directive
    still resolves via `resolve_cli`, which never consults `assembler_name`).

    F2 (cold review 2026-08-19): a directive carrying a `cli` key for one
    of `_OP_MIGRATED_VERBS` is refused here, before `apply_base.
    execute_directives` even sees it -- `apply_base.resolve_cli` (the seam
    a `cli`-keyed directive resolves through) never calls
    `assert_dispatchable`, so a migrated verb arriving `cli`-keyed (a
    second call site that skips `_migrate_op_named_directives`, or a
    resumed/replayed decision object read from disk with the original
    `cli` key) would dispatch the same adapter with the admission control
    silently absent. Returned as `APPLY_EXIT_TRANSPORT_FAIL` -- the same
    whole-run-refusal shape `apply_base.execute_directives` itself returns
    for an `UnrecognizedDirective` from its own pre-validation pass, never
    a raised exception out of this wrapper (its caller, `apply()`, expects
    an `(exit_code, report)` tuple here, not a propagating exception).
    Self-contained to this module -- no `apply_base` change."""
    stray = [d.get("id") for d in directives if d.get("cli") in _OP_MIGRATED_VERBS]
    if stray:
        return apply_base.APPLY_EXIT_TRANSPORT_FAIL, {
            "error": f"{stray!r} carry a 'cli' key for an op-migrated verb; emit 'op'",
            "landed": [],
        }
    return apply_base.execute_directives(
        directives,
        judgment_points,
        repo_root,
        _CLI_DISPATCH,
        decisions=decisions,
        compensators=_D1_COMPENSATORS,
        composition_budget=composition_budget,
        assembler_name="baton_assemble",
    )


def _warn_if_spinoff_mint_self_claimed(root: Path, committed_artifact_path: str) -> None:
    """C10 (docs/plans/2026-08-19-batons-unify-into-one-successor.md § C10):
    asserts, rather than special-cases, why authoring a spinoff can never
    trip `pickup_assemble.compute_baton_unification_verdict`'s unification
    routing -- that routing triggers on ADOPTING a CLAIMED artifact (see its
    own docstring, § (a) "held set"), and this module never calls into
    `pickup_assemble` at all (`apply()` mints via `_execute_directives`'s
    closed `_CLI_DISPATCH` and commits via `_scoped_commit` -- no adopt call
    site exists in this file). The discriminator is therefore the CLAIM, not
    the mint: a freshly-authored spinoff is provably never claimed by its own
    author, so there is nothing a held-set read could ever pick up.

    This assertion PROVES that property on every spinoff apply() run rather
    than asserting it once in prose -- a future change that stamped
    `status: claimed`/`claimed_by` onto a spinoff's OWN mint (as opposed to
    the origin baton `handoff.author_fork` self-resolves the author's
    existing claim FROM, which this never touches) would silently open the
    exact unification-on-mint hole this chunk exists to keep shut. Raises
    `AssertionError` -- a genuine invariant violation, not a business
    refusal apply_base's own exit-code vocabulary should model.

    Best-effort read: an unreadable/missing file or absent frontmatter
    declines silently (nothing to assert about a file this run did not
    successfully commit)."""
    target = root / committed_artifact_path
    try:
        text = target.read_text(encoding="utf-8")
    except OSError:
        return
    split = split_frontmatter(text)
    if split is None:
        return
    status = read_fm_field_unquoted(split.fm_text, "status")
    claimed_by = read_fm_field_unquoted(split.fm_text, "claimed_by")
    if status == "claimed" or claimed_by:
        # OBSERVABLE, NOT FATAL, and deliberately not a bare `assert`.
        # Two reasons, both about where this runs: it fires AFTER the mint has
        # been committed, so raising would destroy the report of a mutation
        # that already landed on disk — the operator would be told the run
        # failed while the artifact sits there committed. And a bare `assert`
        # is stripped under `python -O`, so an invariant that only holds when
        # assertions are enabled is not an invariant. The real drift guard for
        # this property is structural and lives in the tests: this module
        # imports none of the unification surface, so it cannot reach it.
        print(
            f"baton-assemble apply: spinoff mint at {committed_artifact_path!r} "
            f"landed self-claimed (status={status!r}, claimed_by={claimed_by!r}); "
            "a spinoff's own mint must never claim itself. Release the claim "
            "before adopting it.",
            file=sys.stderr,
        )


def _resolve_explicit_session_id(session_id: Optional[str]) -> Optional[str]:
    return apply_base.resolve_explicit_session_id(session_id, env_read_order=_SESSION_ENV_READ_ORDER)


def _session_identity(session_id: str):
    return apply_base.session_identity(session_id, env_vars=_SESSION_ENV_VARS)


#: exit_code -> caller-legible `status` label, stamped onto every `apply()`
#: return by `_finalize_report` below. Closes a distinct defect from the
#: `--help`/flag-shape one above: a partially-applied run (some directives
#: landed, one raised) used to surface as one bare `{"error": ..., "failed_
#: directive": ...}` string -- distinguishable from a clean run only by
#: knowing this module's private exit-code enum. `status` makes "fully
#: applied" vs "partially applied" vs "nothing applied" legible in the JSON
#: body itself, not only in the process exit code a caller may not check.
#:
#: A DEGRADE is deliberately not a status of its own: a run whose only
#: non-success is a directive declining for a known reason DID fully apply,
#: and reports `"ok"`. "Did anything decline" is answered by the report's
#: top-level `degraded` list instead (see `_collect_degraded`) -- a separate
#: question from "did every directive that ran apply", which is what these
#: labels answer. Do NOT add a `"degraded"` label here: it would make a
#: clean-but-declined run indistinguishable from a broken one for every
#: caller that branches on `status`, which is the confusion this pair of
#: surfaces exists to remove.
_STATUS_LABELS: dict[int, str] = {
    APPLY_EXIT_OK: "ok",
    apply_base.APPLY_EXIT_HALTED_AT_JUDGMENT: "halted_at_judgment",
    apply_base.APPLY_EXIT_CLAIM_DENIED: "claim_denied",
    APPLY_EXIT_TRANSPORT_FAIL: "transport_fail",
    apply_base.APPLY_EXIT_PARTIAL_MUTATION: "partial",
}

#: composition-budget pre-mutation breach (chunk C10,
#: docs/plans/2026-08-15-composition-invocation-budgets.md) reuses
#: `APPLY_EXIT_CLAIM_DENIED`'s numeric position -- both carry `landed: []`
#: -- but is NOT a claim denial: no claim was ever evaluated, a
#: composition budget was. `apply_base.execute_directives` discriminates
#: the two causes with an additive `report["budget_breach"]` string key,
#: present only when the breach fired. `_finalize_report` below checks
#: for that key BEFORE falling back to `_STATUS_LABELS`, so a budget
#: breach is never mislabelled `"claim_denied"` for a caller branching on
#: `status` -- distinguishable causes, per the same legibility goal
#: `_STATUS_LABELS`' own "do NOT add a degraded label" comment above
#: serves, without touching `degraded` semantics or minting a new ladder
#: member.
_BUDGET_BREACH_STATUS = "budget_breach"


def _finalize_report(exit_code: int, report: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Single chokepoint every `apply()` return path funnels through.
    Guarantees `landed` is always present as a list -- including on an
    early transport-failure return that never reached directive dispatch,
    where nothing landed but the key was previously just absent -- and
    stamps `status` (see `_STATUS_LABELS`) so a partially-applied run
    (`d1`/`d2` landed, `d4` failed) is never mistaken for a clean one by a
    caller that only reads the `error` field.

    A `report["budget_breach"]` key (§ `_BUDGET_BREACH_STATUS`) takes
    precedence over `_STATUS_LABELS`: it means `execute_directives`'
    pre-mutation composition-budget boundary fired, reusing
    `APPLY_EXIT_CLAIM_DENIED`'s exit code for its `landed: []` shape
    without this being an actual claim denial.

    VERDICT PLACEMENT (2026-08-25, the legibility half of bug backlog
    `2026-08-25-spinoff-brief-then-apply-mints-two-batons-and-adopts-the-stub-
    as-origin.yaml`). `status` used to be the LAST key stamped onto a report
    that `main_apply` prints as multi-hundred-line indented JSON, so an
    operator reading the head of the output -- the ordinary shape,
    `| Select-Object -First N` / `| head -N` -- saw everything except whether
    the run had worked. In the recorded incident that cost a re-run of a
    command that had already landed, and the re-run minted a second baton.

    Two changes, one fact: `status` and a one-line `verdict` are moved to the
    FRONT of the returned mapping (`json.dumps` preserves insertion order, so
    they are the first thing printed), and the same `verdict` line goes to
    stderr, where it survives a filter that keeps only stdout's head. It is a
    RENDERING of keys the report already carries -- no new fact, no second
    source of truth for whether the run landed."""
    report = dict(report)
    report.setdefault("landed", [])
    if "budget_breach" in report:
        status = _BUDGET_BREACH_STATUS
    else:
        status = _STATUS_LABELS.get(exit_code, "unknown")
    verdict = _verdict_line(status, report)
    print(f"baton-assemble apply: {verdict}", file=sys.stderr)
    # Both keys are dropped from the spread before it is applied. A trailing
    # `**report` WINS over the explicit entries ahead of it (later duplicate key
    # wins in a dict literal), so a report arriving with either key already set
    # would silently discard the values computed here -- a verdict lying about
    # whether the run landed, which is the exact failure class this function
    # exists to close. No caller populates either today; this makes that a
    # guarantee rather than a coincidence nothing checks.
    report.pop("status", None)
    report.pop("verdict", None)
    return exit_code, {"status": status, "verdict": verdict, **report}


def _verdict_line(status: str, report: dict[str, Any]) -> str:
    """The whole run in one line: what happened, what landed, what was
    committed -- or, on a failure, the first line of why.

    Composed ONLY from keys `_finalize_report` already holds. Deliberately not
    a second predicate for "did this run land": a caller that branches on the
    verdict string rather than on `status`/`landed` is reading the label
    instead of the fact.

    Error text is truncated and newline-collapsed: this is a one-line summary,
    and a multi-line error pasted into it would reintroduce exactly the
    scrollback the line exists to cut. The full `error` value stays in the
    report, one key below."""
    landed = report.get("landed") or []
    if landed:
        what = "landed " + ", ".join(str(d) for d in landed)
    else:
        what = "nothing landed"

    # `landed` counts an `already_satisfied` directive too (that accounting is
    # `apply_base.execute_directives`', not this module's), so on a replay the
    # bare count reads as work that did not happen. Naming the replayed ids
    # keeps the headline honest without re-deriving what landed.
    replayed_ids = [
        str(entry.get("directive_id"))
        for entry in (report.get("replayed") or [])
        if isinstance(entry, dict) and entry.get("directive_id")
    ]
    if replayed_ids:
        what += " (" + ", ".join(replayed_ids) + " replayed, not re-run)"

    sha = report.get("commit_sha")
    if sha:
        what += f"; committed {str(sha)[:12]}"

    error = report.get("error")
    if error:
        flat = " ".join(str(error).split())
        if len(flat) > 160:
            flat = flat[:157] + "..."
        what += f"; {flat}"

    return f"{status} — {what}"


def _collect_directive_commits(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Names every commit this run produced that `apply()` did NOT make
    itself, so the report accounts for the whole git history the run wrote.

    2026-07-29 legibility fix. `report["commit_sha"]` names ONE commit -- the
    `_scoped_commit` over the successor artifact -- but d6 (`handoff.
    supersede_predecessor`, composing `housekeeping.cycle`) does its
    own `git mv` + commit internally. An operator reading a report with a
    single `commit_sha` after a run that produced two commits has no way to
    tell whether the predecessor's rename is committed or sitting unstaged
    with its deletion side stranded -- so they go and find out by hand
    (observed live, 2026-07-29: a `git log` + two-path history walk that the
    report should simply have answered).

    The archival leg returns `moved: bool` and no sha (see
    `ops/handoff_archive_transition.py`'s return contract, relayed verbatim
    under `transition`), so this reports the fact and the committing
    directive, never a fabricated sha. An archived-predecessor stamp-in-place
    performs no move and therefore contributes no entry.

    `committed_by` NAMES THE LIVE DOOR, not the leg. It said
    `handoff.archive_transition` until 2026-09-02 -- a key that has been in
    `SUSPENDED_OPS` since the d6 rewire (canonical history:
    `coordinator_core/tests/test_housekeeping_is_the_one_job.py ::
    _PERMITTED_DIRECT_IMPORTERS`), so an operator reading this report row was
    handed a name they cannot invoke, cannot look up, and cannot use to find
    what made the commit.
    """
    commits: list[dict[str, Any]] = []
    for result in report.get("results", []) or []:
        detail = result.get("detail") or {}
        if detail.get("cli") != "handoff.supersede_predecessor":
            continue
        if (detail.get("result") or {}).get("moved"):
            commits.append(
                {
                    # `"id"`, not `"directive_id"` -- `apply_base.
                    # DirectiveResult.to_report()` is the one authority on this
                    # report row's key names. This read said `"directive_id"`
                    # when it landed (21aae033), so the entry it built always
                    # reported `None` for the very directive it exists to name;
                    # its own test hand-built the row with the same wrong key
                    # and so agreed with the bug. Any future reader of a
                    # `results[]` row takes its key names from `to_report`.
                    "directive_id": result.get("id"),
                    "committed_by": "housekeeping.cycle",
                    "what": "predecessor git-mv into archive/handoffs/, committed by the op itself",
                    "sha": None,
                }
            )
    return commits


def _collect_degraded(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Hoists every directive-level degrade to ONE top-level report key, the
    same legibility contract `_collect_directive_commits`/`_collect_replayed_
    directives` serve for commits and replays.

    2026-08-03. Handlers here degrade rather than raise (d3's
    `handoff.author_fork` stamp-mode field degrades, and d6's DR-242 gate as
    of this same fix; d4's now-retired `render-project-tracker` handler also
    degraded), and a
    degrade correctly leaves `status: "ok"` -- the run applied. The cost was
    that the ONLY machine-readable trace sat at
    `report["results"][i]["detail"]["degraded"]`, two levels down a list a
    caller has to iterate itself. Read live: an operator scanning a report for
    "did anything not happen" found either a bare `ok` or (when an unrelated
    directive had failed) a `partial` they then misattributed to the degrade.
    `status` answers "did every directive that ran apply"; this key answers
    "did any directive decline", and the two are genuinely different questions.

    Additive only -- no existing key changes meaning or shape, and a run with
    no degrades reports `[]` rather than omitting the key, so "nothing
    declined" and "this report does not say" stay distinguishable. Normalizes
    both in-tree degrade shapes (a single dict; d3's list-of-field-degrades)
    into one flat list of rows.
    """
    degraded: list[dict[str, Any]] = []
    for result in report.get("results", []) or []:
        detail = result.get("detail") or {}
        entry = detail.get("degraded")
        if not entry:
            continue
        rows = entry if isinstance(entry, list) else [entry]
        for row in rows:
            degraded.append(
                {
                    # `"id"` -- `apply_base.DirectiveResult.to_report()` is the
                    # one authority on this row's key names.
                    "directive_id": result.get("id"),
                    "cli": detail.get("cli"),
                    **(row if isinstance(row, dict) else {"reason": str(row)}),
                }
            )
    return degraded


def _collect_replayed_directives(
    directives: list[dict[str, Any]], report: dict[str, Any]
) -> list[dict[str, Any]]:
    """Names every directive this run reported as `landed` WITHOUT dispatching
    its handler, and why -- the replay half of the same legibility contract
    `_collect_directive_commits` above serves for commits.

    2026-07-29 (idempotent-replay fix). `apply_base.execute_directives`'s
    contract is that an `already_satisfied` directive still appears in
    `results`/`landed` -- deliberately, so a replay's report is comparable to a
    clean run's. The cost is that a converged re-run and a clean run are
    indistinguishable from `landed` alone: both say "d1, d2, d4, d5, d6". An
    operator re-running `apply` after a partial abort is specifically asking
    "what did this actually do the second time" and must not be answered with a
    silent green.

    The reason string is NOT derived here -- it is
    `directives[].already_satisfied_reason`, written by `_build_directives` at
    the one place the satisfaction predicate is evaluated. This function only
    joins it to the execution result, so there is no second definition of why a
    directive was skipped.
    """
    reasons = {
        d.get("id"): d.get("already_satisfied_reason")
        for d in directives
        if d.get("already_satisfied")
    }
    replayed: list[dict[str, Any]] = []
    for result in report.get("results", []) or []:
        if not result.get("already_satisfied"):
            continue
        # `to_report()` keys this "id" (see apply_base.DirectiveResult).
        directive_id = result.get("id")
        replayed.append(
            {
                "directive_id": directive_id,
                "reason": reasons.get(directive_id),
            }
        )
    return replayed


def _report_replay_to_stderr(replayed: list[dict[str, Any]]) -> None:
    """Prints the replay account to stderr, matching this module's existing
    stderr-for-non-fatal-advisory convention (`_usage`, the author_fork degrade
    print). stdout stays the machine
    surface -- `main_apply` prints the JSON report there and nothing else."""
    if not replayed:
        return
    ids = ", ".join(str(entry["directive_id"]) for entry in replayed)
    print(
        f"baton-assemble apply: REPLAY -- {len(replayed)} directive(s) already "
        f"satisfied on disk and reported as landed WITHOUT re-dispatching: {ids}. "
        "This run is continuing a prior partially-applied run rather than "
        "starting one.",
        file=sys.stderr,
    )
    for entry in replayed:
        print(
            f"  {entry['directive_id']}: {entry['reason'] or 'no reason recorded'}",
            file=sys.stderr,
        )


def _compute_commit_message(kind: str, basename: str, landed: list[str]) -> str:
    summary = ", ".join(landed) if landed else "no-op"
    return f"baton-assemble apply: {kind} {basename} ({summary})"


_SCAFFOLD_BODY_PLACEHOLDER_RE = re.compile(
    r"^\s*<!--\s*(?:Replace with\b|What did you learn that you'd resent re-deriving\?)",
    re.MULTILINE,
)


def _unfilled_scaffold_reasons(root: Path, artifact_rel_path: str) -> list[str]:
    """Why a minted handoff still reads as the raw scaffold: placeholder
    title or summary, or a section left as the scaffold's HTML-comment
    prompt. Empty when the file is unreadable or filled in -- an unreadable
    path is not evidence of a scaffold, so the commit proceeds as before."""
    if not artifact_rel_path:
        return []
    path = Path(artifact_rel_path)
    if not path.is_absolute():
        path = root / path
    try:
        split = split_frontmatter(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return []
    if split is None:
        return []
    reasons: list[str] = []
    for key in ("title", "summary"):
        value = read_fm_field_unquoted(split.fm_text, key)
        if value and value.startswith("PLACEHOLDER"):
            reasons.append(f"{key} is still the scaffold placeholder")
    if _SCAFFOLD_BODY_PLACEHOLDER_RE.search(split.body_with_leading_newline):
        reasons.append("body still holds the scaffold's HTML-comment placeholders")
    return reasons


def _scoped_commit(repo_root: Path, artifact_rel_path: str, kind: str, basename: str, landed: list[str]) -> Optional[str]:
    message = _compute_commit_message(kind, basename, landed)
    return apply_base.scoped_commit(repo_root, artifact_rel_path, message, _run_git)


def _scratch_citation_advisory(root: Path, artifact_rel_path: str) -> Optional[str]:
    """The scratch-citation advisory for the artifact as it sits on disk; None when
    it cites nothing or cannot be read."""
    from coordinator_core.session import scratch_citations

    try:
        text = (root / artifact_rel_path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return scratch_citations.advisory(artifact_rel_path, text, root)


def _cleanup_orphan_on_commit_pipeline_error(root: Path, artifact_rel_path: str) -> None:
    """Removes the just-scaffolded (and, for spinoff, already-stamped)
    successor artifact when `_scoped_commit` raises AFTER every directive
    (including d3's `handoff.author_fork` stamp) has already landed on disk.

    CALL-SITE PRECONDITION: the caller must only invoke this for a path this
    run itself authored -- `lineage["output_path"]`, never the malformed-
    envelope fallback to `effective_artifact_path` (the predecessor handoff
    or the plan being handed off, a pre-existing artifact this run did not
    create). Deleting that fallback path would be data loss, not orphan
    cleanup; see the call site's own guard.

    THE GAP THIS CLOSES (spec 5,
    `state/handoffs/2026-08-21-scaffold-knows-the-session.md`). `_D1_
    COMPENSATORS` (`_compensate_d1_scaffold`) only fires from `apply_base
    .execute_directives`'s own `except Exception` branch -- i.e. only when a
    LATER DIRECTIVE raises (`APPLY_EXIT_PARTIAL_MUTATION`), never when every
    directive succeeds (`APPLY_EXIT_OK`) and the failure happens afterward,
    in `apply()`'s own commit step (`apply_base.scoped_commit` raises
    `RuntimeError` on a failed `git add`/`git commit`). That failure mode
    left the scaffold fully written and stamped -- unclaimed by git (never
    staged, so `git status` shows it untracked) -- exactly the "unclaimed,
    untracked artifact" defect B's incident describes: a second `apply` run
    later found it via `handoff.author_fork`'s claim scan and mis-derived
    provenance from it.

    WHY THIS SHAPE, NOT "make the scaffold write the last step" (spec 5's
    other offered option). d1 (the scaffold write) must run FIRST --
    `handoff.author_fork`'s stamp mode and every other directive in this
    module's `_CLI_DISPATCH` operate ON the file d1 creates; reordering
    would mean inventing a way for those directives to stage their writes
    against a file that does not yet exist on disk. Cleaning up the one
    artifact this run created, on the one path that can strand it after
    every directive already succeeded, is the smaller and less invasive
    change.

    Unlike `_compensate_d1_scaffold`, this is NOT gated on
    `_is_pristine_generator_scaffold` -- by the time `_scoped_commit` runs,
    every directive (including d3's provenance stamp) has already succeeded,
    so the file legitimately carries real content the pristine-scaffold
    predicate would treat as "operator work" and refuse to delete. That
    guard exists to protect content a HUMAN added between runs; nothing
    human-authored can have touched this file within a single `apply()`
    call, so deleting it unconditionally here is safe -- it is exactly what
    this run itself just wrote.

    UNSTAGES AS WELL AS UNLINKS. `apply_base.scoped_commit` runs `git add`
    then `git commit` as two independently-raising steps -- when `git add`
    succeeded and `git commit` then failed (hook rejection, lock contention,
    unrelated git error), the path IS staged at the moment this fires, so
    `target.unlink()` alone would leave a stale staged blob in the index for
    a path no longer on disk: a later broad `git add`/`git commit` (this run
    or a peer's) could resurrect the "cleaned up" content into history,
    defeating the whole anti-orphan purpose. `git reset -- <path>` undoes
    the stage; best-effort, same posture as the unlink below, and run before
    the unlink so a reset failure still leaves the unlink attempted.

    Best-effort, matching `_compensate_d1_scaffold`'s own posture: any
    failure removing the file (already gone, permission error, etc.) is a
    silent no-op -- this runs as a REACTION to an already-failed commit
    step, and must never mask or replace the original commit error the
    caller re-raises after calling this. Path containment
    (`assert_in_repo_root`) is checked for the same reason `apply_base.
    scoped_commit` checks it before touching the path -- a malformed
    `artifact_rel_path` must not walk this cleanup outside the repo; an
    out-of-root path is treated as "nothing to clean up", not an error.
    """
    if not artifact_rel_path:
        return
    try:
        target = assert_in_repo_root(Path(artifact_rel_path), root)
    except OutOfRepoPath:
        return
    try:
        _run_git(["reset", "--", artifact_rel_path], root)
    except Exception:
        pass
    try:
        if target.is_file():
            target.unlink()
    except OSError:
        pass


def _pickup_readiness_conflict(root: Path, artifact_rel_path: str) -> Optional[dict[str, Any]]:
    """Re-read a just-minted handoff AFTER the commit (and any cascade that
    followed it) and return a conflict dict when it is no longer pickup-ready:
    a terminal `deployment_state` (e.g. a continuation the deliverable cascade
    stamped `shipped`) or `pickup_ready: false`. None when the record reads
    live and ready, or is unreadable (nothing to assert)."""
    if not artifact_rel_path:
        return None
    path = Path(artifact_rel_path)
    if not path.is_absolute():
        path = root / path
    try:
        split = split_frontmatter(path.read_text(encoding="utf-8"))
    except OSError:
        return None
    if split is None:
        return None
    state = read_fm_field_unquoted(split.fm_text, "deployment_state")
    ready = read_fm_field_unquoted(split.fm_text, "pickup_ready")
    problems: list[str] = []
    if state in HANDOFF_TERMINAL_DEPLOYMENT:
        problems.append(f"deployment_state is terminal ({state})")
    if ready is not None and ready.strip().lower() == "false" and state != "awaiting_gate":
        problems.append("pickup_ready is false")
    if not problems:
        return None
    return {
        "path": str(artifact_rel_path),
        "deployment_state": state,
        "pickup_ready": ready,
        "shipped_in": read_fm_field_unquoted(split.fm_text, "shipped_in"),
        "problems": problems,
    }


def _record_mint_into_baton(root: Path, artifact_rel_path: str) -> None:
    """Record a just-minted baton's own path into THIS session's
    `baton.json` (`session_baton.store.merge_baton`, `minted_artifacts` --
    dedup-extends, so a replayed or resumed `apply` of the same artifact is a
    no-op here).

    THE DEFECT THIS CLOSES. A mint is a silent write into the work-state of a
    session that is then accountable for it. Coordinator-content-repo's `/pickup` minted a
    successor two seconds after a claim and the session never knew: the first
    signal was a `deliverable_id` collision three and a half hours later, and
    only because the ids happened to clash (`cross-repo/inbox/2026-08-20-doe-
    claude-em-auto-baton-should-not-surprise-its-session.md`). Their PM's
    framing is that not-knowing outranks the mis-firing, and it survives
    every fix to the firing rule: the next silent mutation is invisible
    again.

    WHY THE FIX IS SPLIT ACROSS TWO REPOS, and why this half is the one that
    was missing. The announce leg is theirs -- `runtime-tripwire-em-check.py
    :: _baton_advisory_text`, already emitting into the `UserPromptSubmit`
    `additionalContext` envelope for the session baton. Their hook's ONLY
    human-facing surface is that event (no `PostToolUse` registration), so it
    can announce only what it can read off disk at the next prompt, and there
    was nothing to read: `baton_assemble`'s only other `merge_baton` call
    (`_record_commits_into_baton`) passed `commits=` alone, so a minted
    handoff's path was never written anywhere. This function is that missing
    signal; the shape was ours to pick and they asked us to pick it.

    Negative-spec: `minted_artifacts`, never `adopted_artifacts`. The two are
    opposites -- adopted is what the operator chose to pick up and is the
    basis for NAMING the session's baton, minted is what the engine handed
    them unasked. Folding a mint into the adopted list would name a session
    after an artifact it never chose, and would make a mint indistinguishable
    from a pickup to every reader of the record, including the announce leg
    that has to word the two differently.

    Fail-open, matching `_record_commits_into_baton` and `session_baton.store`
    throughout: an unresolvable session id or an unwritable store is
    swallowed. This runs AFTER the artifact is committed, so raising here
    would fail a run whose real work already landed -- and an advisory that
    can break a mint is worse than one that occasionally misses.
    """
    if not artifact_rel_path:
        return
    try:
        sid = _resolve_current_session_id()
    except Exception:  # noqa: BLE001 — advisory write must never raise into apply()
        return
    if not sid:
        return
    try:
        from coordinator_core.session_baton.store import merge_baton

        merge_baton(sid, cwd=str(root), minted_artifacts=[artifact_rel_path])
    except Exception:  # noqa: BLE001 — advisory write must never raise into apply()
        pass


def _record_commits_into_baton(root: Path) -> None:
    """Merge this session's Session-Id-attributed commit shas
    (`session.commits`, a full-history `git log` walk) into its baton record
    (`session_baton.store.merge_baton`, dedup-extends). Runs on the handoff
    write path after `_scoped_commit`, so the handoff's own commit is
    included; `brief` stays spawn-free for this lookup.

    Fail-open: an advisory record must never fail a run whose work landed.
    """
    try:
        sid = _resolve_current_session_id()
    except Exception:  # noqa: BLE001 — advisory write must never raise into apply()
        return
    if not sid:
        return
    try:
        from coordinator_core.ops.session_commits import resolve_session_commits
        from coordinator_core.session_baton.store import merge_baton

        shas = [c["sha"] for c in resolve_session_commits(root, sid)]
        if shas:
            merge_baton(sid, cwd=str(root), commits=shas)
    except Exception:  # noqa: BLE001 — advisory write must never raise into apply()
        pass


def apply(
    kind: str,
    artifact_path: str,
    *,
    session_id: Optional[str] = None,
    repo_root: Optional[Path] = None,
    decisions: Optional[dict[str, Any]] = None,
    title: Optional[str] = None,
    explicit_deliverable_id: Optional[str] = None,
) -> tuple[int, dict[str, Any]]:
    """`apply <kind> <artifact-path> [--session-id <id>] [--decisions <json>]
    [--title <text>]` -- recomputes the brief in-process and executes its
    `directives[]` through the closed dispatch table via
    `apply_base.execute_directives`. Returns `(exit_code, report)`;
    `report["landed"]` names exactly which directive ids mutated state.
    `title`, when supplied, is forwarded to `brief()` so d1's scaffold
    directive carries `--title=<title>`; omitted entirely otherwise.

    `explicit_deliverable_id` (spinoff only) is likewise forwarded, so a
    fork that must CARRY an existing deliverable_id never re-mints one.
    Negative spec: this parameter existed on `brief()` alone until
    2026-08-15, which made the documented flag reachable only on the
    read-only verb -- every `apply` silently minted a fresh id and broke
    the spine join the flag exists to preserve."""
    from coordinator_core.baton_assemble import TransportFailure, brief, resolve_repo_root
    from coordinator_core.repo_identity_gate import compute_repo_identity_gate  # C3: foreign-repo gate

    composition_budget = make_fleet_budget("baton_assemble")

    repo_root_was_cwd_derived = repo_root is None
    root = repo_root or resolve_repo_root()
    if root is None:
        return _finalize_report(
            APPLY_EXIT_TRANSPORT_FAIL, {"error": "could not resolve a git worktree root"}
        )

    resolved_sid = _resolve_explicit_session_id(session_id)
    if resolved_sid is None:
        return _finalize_report(
            APPLY_EXIT_TRANSPORT_FAIL,
            {
                "error": (
                    "no session id resolvable via --session-id or "
                    f"{'/'.join(_SESSION_ENV_READ_ORDER)} -- refusing the ambient tier-4 sentinel"
                ),
            },
        )

    # C3 (docs/plans/2026-08-11-ceremony-closes-against-a-foreign-repo.md):
    # the C1 foreign-repo gate. `apply()` always passes an explicit `root` to
    # `brief()` below (it must, to keep both computing off the SAME resolved
    # root) -- so brief()'s own cwd-derived refusal check never fires from
    # this call chain, and the refusal decision has to be made HERE, against
    # apply()'s own `repo_root` parameter, mirroring the `root = repo_root or
    # resolve_repo_root()` gating shape used at every other site in this plan.
    # brief() still independently records the SAME verdict into its own
    # envelope's `gates["repo_identity"]` (see baton_assemble.brief) -- this
    # call is only for the refusal decision, not a second source of truth.
    repo_identity_gate = compute_repo_identity_gate(root, resolved_sid)
    if repo_root_was_cwd_derived and repo_identity_gate["verdict"] == "MISMATCH":
        return _finalize_report(APPLY_EXIT_TRANSPORT_FAIL, {"error": repo_identity_gate["message"]})

    with _session_identity(resolved_sid):
        try:
            brief_result = brief(
                kind,
                artifact_path,
                decisions=decisions,
                repo_root=root,
                title=title,
                # The SAME id this apply run resolved and bound into
                # `_session_identity` — passed explicitly because that
                # binding is invisible to `core.resolve_session_id`, which
                # brief()'s own handoff self-resolution goes through.
                session_id=resolved_sid,
                **(
                    {"explicit_deliverable_id": explicit_deliverable_id}
                    if explicit_deliverable_id is not None
                    else {}
                ),
            )
        except TransportFailure as exc:
            return _finalize_report(APPLY_EXIT_TRANSPORT_FAIL, {"error": str(exc)})
        except ValueError as exc:
            return _finalize_report(APPLY_EXIT_TRANSPORT_FAIL, {"error": str(exc)})

        decision = brief_result.decision_object
        # C5: rewrites the two op-shaped verbs (`handoff.stamp_phase`,
        # `handoff.author_fork`) from `cli`- to `op`-keyed directives --
        # see the discriminator comment above `_CLI_DISPATCH` for why this
        # happens here rather than in `_build_directives`.
        directives = _migrate_op_named_directives(decision.get("directives", []))
        judgment_points = decision.get("judgment_points", [])
        # `brief()` normalizes a bare-slug `artifact_path` (see
        # `baton_assemble._normalize_artifact_path`) and threads the resolved
        # value back into the envelope's own `artifact.path` -- the RAW
        # `artifact_path` parameter above is legitimately used ONLY to
        # recompute the brief; anything read back out must use the normalized
        # value the envelope reports, never the raw parameter. (Historically
        # this fed the `_scoped_commit` pathspec too, because a bare-slug
        # invocation otherwise staged a nonexistent path while d1 scaffolded
        # the normalized one. The pathspec now comes from
        # `lineage["output_path"]` instead -- a superset of that fix, since the
        # two are equal in exactly the bare-slug case it was written for; see
        # the block below. This value survives as the input-side identity and
        # as that block's malformed-envelope fallback.)
        artifact_meta = decision.get("artifact")
        effective_artifact_path = (
            artifact_meta.get("path") if isinstance(artifact_meta, dict) else None
        ) or artifact_path

        # THE COMMIT PATHSPEC IS THE PATH THIS RUN WROTE, not the path it READ.
        #
        # 2026-07-29 break-class fix, found by the idempotent-replay suite. The
        # pathspec used to be `effective_artifact_path` -- the INPUT artifact
        # (`artifact.path`, the predecessor handoff or the plan being handed
        # off). In the bare-slug mint convention `output_path` and
        # `artifact_path` coincide, which is why that read as correct for as
        # long as it did; in every OTHER shape it staged the wrong file. Two
        # separate consequences, both live:
        #
        #   1. The freshly-minted successor -- the ONE load-bearing artifact of
        #      the whole run -- was never committed at all, while whatever
        #      uncommitted edits the input happened to be carrying were.
        #   2. `/handoff`'s DEFAULT shape (artifact-path omitted, so
        #      `_resolve_held_handoff_for_session` supplies the qualified
        #      predecessor path) ended in an UNCAUGHT `RuntimeError` out of
        #      `apply_base.scoped_commit`: d6 had already `git mv`'d the
        #      predecessor into `archive/handoffs/` and committed that, so
        #      `git add -- <predecessor>` came back rc=128 "did not match any
        #      files". Every directive had landed, d6's own commit was in
        #      history, and the operator got a traceback and an uncommitted
        #      baton -- which is precisely the "hand-commit the rest yourself"
        #      residue the replay work exists to end.
        #
        # `lineage["output_path"]` is where d1 scaffolds (and d3/d6 read as the
        # successor), so it is the only correct answer for both the pathspec and
        # the commit message's basename. Falls back to the prior value when a
        # decision object carries no lineage -- a malformed-envelope guard that
        # must not crash (see `test_apply_with_malformed_artifact_key_falls_back_
        # to_raw_artifact_path`).
        lineage_meta = artifact_meta.get("lineage") if isinstance(artifact_meta, dict) else None
        lineage_output_path = (
            lineage_meta.get("output_path") if isinstance(lineage_meta, dict) else None
        )
        committed_artifact_path = lineage_output_path or effective_artifact_path
        basename = Path(committed_artifact_path).name if committed_artifact_path else ""
        # `_cleanup_orphan_on_commit_pipeline_error` may only ever delete an
        # artifact this run authored -- true for `lineage_output_path`, NOT
        # for the `effective_artifact_path` fallback above (a pre-existing
        # predecessor handoff or plan). See that function's own docstring.
        committed_path_is_run_authored = bool(lineage_output_path)

        # d1's own compensator (`_D1_COMPENSATORS`, wired into
        # `apply_base.execute_directives` via `_execute_directives` above)
        # handles a partial-mutation abort where d1 landed but a LATER
        # directive in this same run failed -- see `_compensate_d1_scaffold`'s
        # own docstring; no separate call site is needed here.
        outcome = "directive_failed"
        exit_label = None
        try:
            exit_code, report = _execute_directives(
                directives,
                judgment_points,
                root,
                decisions=decisions or {},
                composition_budget=composition_budget,
            )
            exit_label = apply_base.exit_code_label(exit_code, report)
            if exit_code == APPLY_EXIT_OK:
                outcome = "success"
            elif exit_code == apply_base.APPLY_EXIT_PARTIAL_MUTATION:
                outcome = "partial_mutation"
        finally:
            flush_composition_record(composition_budget, outcome, exit_code_label=exit_label)

        # Present unconditionally, including as [] -- same reasoning as
        # `commits` below.
        report["replayed"] = _collect_replayed_directives(directives, report)
        _report_replay_to_stderr(report["replayed"])

        # Present unconditionally, including as [] -- same reasoning as
        # `replayed` above and `commits` below; see `_collect_degraded`.
        report["degraded"] = _collect_degraded(report)

        # C3 (docs/plans/2026-08-11-ceremony-closes-against-a-foreign-repo.md):
        # the MATCH/UNRESOLVED verdict this run's own gate above computed --
        # states plainly the check could not run (UNRESOLVED) rather than
        # implying it passed, mirroring `build_envelope`'s `gates["repo_
        # identity"]` shape used by `brief()`'s own envelope.
        report["gates"] = {"repo_identity": repo_identity_gate}

        commits = _collect_directive_commits(report)
        unfilled = (
            _unfilled_scaffold_reasons(root, committed_artifact_path)
            if kind == "handoff" and committed_path_is_run_authored
            else []
        )
        if unfilled and exit_code in (APPLY_EXIT_OK, apply_base.APPLY_EXIT_HALTED_AT_JUDGMENT):
            owed = next((d["next"] for d in report["degraded"] if d["reason"] == "successor-fill-owed"), None)
            next_step = owed or (
                "fill the title/summary/sections, then commit: "
                f'coordinator-safe-commit "<subject>" -- {committed_artifact_path}'
            )
            report["commit_sha"] = None
            report["commit_withheld"] = {
                "path": committed_artifact_path,
                "reasons": unfilled,
                "next": next_step,
            }
            print(
                f"baton-assemble apply: commit withheld for {committed_artifact_path} -- "
                f"{'; '.join(unfilled)}. Next: {next_step}",
                file=sys.stderr,
            )
        elif exit_code in (APPLY_EXIT_OK, apply_base.APPLY_EXIT_HALTED_AT_JUDGMENT):
            try:
                report["commit_sha"] = _scoped_commit(
                    root, committed_artifact_path, kind, basename, report.get("landed", [])
                )
            except Exception:
                # Spec 5 (state/handoffs/2026-08-21-scaffold-knows-the-session.md):
                # every directive already landed on disk at this point -- a
                # commit-step failure here must not strand the just-scaffolded
                # successor as an unclaimed, untracked orphan. See
                # `_cleanup_orphan_on_commit_pipeline_error`'s own docstring.
                if committed_path_is_run_authored:
                    _cleanup_orphan_on_commit_pipeline_error(root, committed_artifact_path)
                raise
            if not report["commit_sha"]:
                report["commit_sha"] = _d6_successor_commit_sha(report)
            if report["commit_sha"]:
                commits.append(
                    {
                        "directive_id": None,
                        "committed_by": "baton-assemble apply (_scoped_commit)",
                        "what": f"the {kind} artifact {committed_artifact_path}",
                        "sha": report["commit_sha"],
                    }
                )
        report["scratch_citations"] = _scratch_citation_advisory(root, committed_artifact_path)
        if report["scratch_citations"]:
            print(report["scratch_citations"], file=sys.stderr)
        # Present unconditionally, including as [] -- an absent key would leave
        # "this run committed nothing" and "this report does not say" the same
        # read, which is the ambiguity this field exists to remove.
        report["commits"] = commits

        if kind == "spinoff" and exit_code == APPLY_EXIT_OK:
            _warn_if_spinoff_mint_self_claimed(root, committed_artifact_path)

        if exit_code == APPLY_EXIT_OK:
            _record_mint_into_baton(root, committed_artifact_path)
            if kind == "handoff":
                _record_commits_into_baton(root)
                if committed_path_is_run_authored:
                    conflict = _pickup_readiness_conflict(root, committed_artifact_path)
                    report["pickup_readiness"] = (
                        {"verdict": "conflict", **conflict} if conflict else {"verdict": "ready"}
                    )
                    if conflict:
                        report["error"] = (
                            f"the minted handoff {committed_artifact_path} is not pickup-ready after "
                            f"the commit: {'; '.join(conflict['problems'])}"
                        )

        return _finalize_report(exit_code, report)


_USAGE_LINE = (
    "usage: {prog} apply <kind> [artifact-path] [--session-id <id>] "
    "[--decisions <json> | --decisions-file <path>] [--title <text>]\n"
    "       --decisions is a JSON object: {{\"<jp-id>\": {{\"disposition\": \"<value>\", ...}}}}\n"
    "       (\"value\" is accepted as an exact equivalent of \"disposition\" -- brief's own\n"
    "        output uses that key). Legal <value>s for a given jp-id are that judgment\n"
    "        point's own dispositions[].value entries from this run's `brief` output."
)


def _usage(prog: str) -> int:
    print(_USAGE_LINE.format(prog=prog), file=sys.stderr)
    return APPLY_EXIT_TRANSPORT_FAIL


def _usage_help(prog: str) -> int:
    """`--help`/`-h` request at ANY parse point in `apply`'s CLI surface --
    prints the usage line to stdout (the conventional --help stream,
    unlike `_usage`'s stderr for a genuine error) and returns
    `APPLY_EXIT_OK` (0), never a usage-error exit.

    Must be checked in `main_apply` BEFORE any positional token is treated
    as `kind`/`artifact_path` -- this closes a reproduced live break:
    `baton-assemble apply handoff --help` used to consume `"--help"`
    straight into `kind, artifact_path = argv[0], argv[1]` with zero
    validation, then ran `apply()` for real, scaffolding a junk handoff
    (`state/handoffs/<date>---help.md`) onto disk before anything
    downstream noticed. `main_apply` now checks every slot `--help`/`-h`
    could land in (bare, the `kind` slot via the leading-`-` flag-shape
    guard, the `artifact_path` slot, and the `tail` flags) before any
    positional value reaches `apply()`."""
    print(_USAGE_LINE.format(prog=prog))
    return APPLY_EXIT_OK


def main_apply(argv: list[str]) -> int:
    # --help/-h checked FIRST, before any positional consumption -- see
    # `_usage_help`'s own docstring for the live break this ordering closes.
    if argv and argv[0] in ("--help", "-h"):
        return _usage_help("baton-assemble apply")

    if not argv:
        return _usage("baton-assemble apply")

    # artifact-path is OPTIONAL for kind="handoff" -- omitted, `brief()`
    # self-resolves the baton this session actually holds from the claim
    # ledger, which is the whole point of the self-resolution seam: requiring
    # the operator to name a path they must first go look up is the guesswork
    # it exists to remove. Mirrors `main()`'s brief-arm parsing exactly; the
    # `apply` arm is the one an operator actually runs, so leaving it
    # mandatory-only would have left the seam unreachable in practice.
    # kind="spinoff" still requires the positional -- its own lineage
    # resolution reads the origin artifact the caller names.
    kind = argv[0]
    _rest = argv[1:]
    if kind == "handoff" and (not _rest or _rest[0].startswith("-")):
        artifact_path = ""
        tail = _rest
    else:
        if len(argv) < 2:
            return _usage("baton-assemble apply")
        artifact_path = argv[1]
        tail = argv[2:]

    # Reject a flag-shaped token wherever a slug/kind is expected -- never
    # silently accept it as a name. Checked BEFORE any repo resolution or
    # directive dispatch, so a mistyped/unsupported flag can never reach
    # `apply()` and mutate disk. `artifact_path`'s `--help`/`-h` case is
    # checked separately (help, not error) ahead of the general flag guard.
    if kind.startswith("-"):
        print(
            f"baton-assemble apply: kind must not look like a flag: {kind!r}",
            file=sys.stderr,
        )
        return APPLY_EXIT_TRANSPORT_FAIL
    if artifact_path in ("--help", "-h"):
        return _usage_help("baton-assemble apply")
    if artifact_path.startswith("-"):
        print(
            f"baton-assemble apply: artifact-path must not look like a flag: {artifact_path!r}",
            file=sys.stderr,
        )
        return APPLY_EXIT_TRANSPORT_FAIL

    if any(tok in ("--help", "-h") for tok in tail):
        return _usage_help("baton-assemble apply")

    session_id: Optional[str] = None
    decisions: Optional[dict[str, Any]] = None
    title: Optional[str] = None
    explicit_deliverable_id: Optional[str] = None
    conflict = detect_conflicting_payload_channels(tail)
    if conflict is not None:
        print(f"baton-assemble apply: {conflict}", file=sys.stderr)
        return APPLY_EXIT_TRANSPORT_FAIL
    i = 0
    while i < len(tail):
        tok = tail[i]
        if tok == "--session-id":
            if i + 1 >= len(tail):
                return _usage("baton-assemble")
            session_id = tail[i + 1]
            i += 2
        elif (payload := resolve_json_payload_flag(tail, i)).consumed:
            if payload.error is not None:
                print(f"baton-assemble apply: {payload.error}", file=sys.stderr)
                return APPLY_EXIT_TRANSPORT_FAIL
            decisions = payload.value
            shape_error = validate_decisions_shape(decisions)
            if shape_error is not None:
                print(f"baton-assemble apply: {shape_error}", file=sys.stderr)
                return APPLY_EXIT_TRANSPORT_FAIL
            i += payload.consumed
        elif tok == "--title":
            if i + 1 >= len(tail):
                return _usage("baton-assemble")
            title = tail[i + 1]
            i += 2
        elif tok == "--deliverable-id":
            if i + 1 >= len(tail):
                return _usage("baton-assemble")
            explicit_deliverable_id = tail[i + 1]
            i += 2
        elif not tok.startswith("-") and title is None and artifact_path:
            # Unambiguous position: once artifact-path and --title are the
            # only two positional/flag slots left, a bare non-flag token
            # here can only be the title. Mirrors `main()`'s brief-arm
            # parsing (`baton_assemble/__init__.py`) -- see that arm's
            # comment for the round-trip this removes.
            title = tok
            i += 1
        elif not tok.startswith("-") and title is None:
            # artifact-path is optional for kind=handoff and was NOT bound
            # from a positional here -- genuinely ambiguous, stays an
            # error, but offers the fix (design-as-offers).
            print(
                f"baton-assemble apply: unrecognized argument {tok!r} — did you "
                f"mean --title {tok!r}?",
                file=sys.stderr,
            )
            return APPLY_EXIT_TRANSPORT_FAIL
        else:
            print(f"baton-assemble apply: unrecognized argument {tok!r}", file=sys.stderr)
            return APPLY_EXIT_TRANSPORT_FAIL

    # CLI door only: `apply()`'s in-process callers mint a successor before
    # any operator exists to title it. Here one does, and an untitled mint is
    # committed under an `untitled-<id>` filename no later edit renames.
    if kind == "handoff" and (
        not (title or "").strip() or title.strip().startswith("PLACEHOLDER")
    ):
        print(
            "baton-assemble apply: a handoff needs a title. "
            'Re-run with --title "<one line naming the work>".',
            file=sys.stderr,
        )
        return APPLY_EXIT_TRANSPORT_FAIL

    exit_code, report = apply(
        kind,
        artifact_path,
        session_id=session_id,
        decisions=decisions,
        title=title,
        explicit_deliverable_id=explicit_deliverable_id,
    )
    print(json.dumps(report, indent=2))
    return exit_code
