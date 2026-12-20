"""coordinator_core.ops.dispatch_emit.cli — the CLI half of
`emit-dispatch-workflow.py`.

Purpose: argument parsing, exit-code mapping, and the thin dispatch to the
op-registered `dispatch.emit` handler plus the engine-owned `restamp`
function — the door-served CLI leg `coordinator/bin/emit-dispatch-workflow.py`
delegates to (S1-C7, docs/plans/2026-09-18-doe-holds-no-scripts.md).

Every real computation lives one layer down:
  - emission (plan or inventory path) is
    `coordinator_core.ops.dispatch_emit.op :: _dispatch_emit`, the SAME
    function the registered `dispatch.emit` op calls — this module invokes
    it in-process, never through a second JSON-RPC round trip, so a CLI
    emission and an op-driven emission of the same plan produce byte-
    identical output by construction (they run the identical call).
  - a re-stamp (`--restamp`) is `op.py :: restamp`, mirroring coordinator-content-repo's
    prior `emit-dispatch-workflow.py :: restamp` wrapper (same refusal
    shape, same serialisation — see that function's own docstring).
  - firing (`--fire`) is `coordinator_core.ops.workflow_fire.fire ::
    fire_workflow` — the ONE spawn this CLI ever makes, and only on the
    `--fire` path; `--plan`, `--inventory`, `--ask`, `--sizing`, and
    `--restamp` alone spawn nothing (S1-C7 AC). Guarded immediately before that spawn by
    `dispatch_emit.op.guard_against_fired_drift`, called with
    `result["sha256"]` (`_dispatch_emit`'s own reply digest, never a
    re-read or re-hashed copy) — refuses a fire whose on-disk script
    changed between this call's emit and its own `--fire` branch (a peer
    overwrote the deterministic emission path in between). Coordinator-content-repo
    parity: `emit-dispatch-workflow.py :: _guard_against_fired_drift`,
    called the same way at its own `fire()` wrapper.

`--inventory --lanes` runs the same `_dispatch_emit` with `lanes=True`: it emits
one script per ready part and prints one `Workflow(...)` line each.

This module owns nothing but argv parsing, the exit-code mapping over
those three functions' own return/raise contracts, and one added step:
running load-aware admission (`admission.await_admission`) before emission
on the plan/inventory/queue routes, merging the returned record into the
printed JSON (docs/plans/2026-09-27-load-aware-workflow-admission.md, C4).
It does NOT derive waves, pathspecs, script text, or receipt shape itself.

Negative-spec:
  - Does NOT pick a sizing's arm: `--ask`/`--sizing` forward to `_dispatch_emit`,
    which composes the one script that sizes, gates and routes in-session;
    `--fire` is refused with either.
  - Does NOT re-implement `_dispatch_emit`'s InventoryPathConflictError,
    ForeignEmissionError, or PathEscapeError refusals — those raise from
    the op function unchanged; this module only maps the exception class
    to an exit code and a stderr line.
  - Does NOT resolve relative `--plan`/`--inventory`/`--out`/`--restamp`
    paths against `--repo-root`. A relative path resolves against the
    caller's cwd (the door carries it, per the S1-C7 plan row) exactly as
    a bare `Path(...)` does — `--repo-root` feeds ONLY the op's
    `target_root`/prompt-anchoring `repo_root` parameter, a narrower and
    deliberately separate use (`op.py :: _repo_root_for_plan`,
    `contained_path`). On the plan route `--repo-root` is pure prompt
    anchoring and genuinely optional; on the queue route it is load-bearing
    for `--queue`/`--profile-dir` containment (`op.py ::
    QueueRootMissingError` fires without a resolved root) — treat the two
    routes' requirement on this flag as different, not one shared
    "optional" claim. an OMITTED `--repo-root` on the queue route
    is no longer automatically `QueueRootMissingError` — `main()` defaults
    it from cwd's own `.git` ancestor first (`_default_repo_root_from_cwd`,
    mirroring `op.py :: _repo_root_for_plan`'s walk), so the refusal is now
    reached only from a cwd with no `.git` ancestor at all, same as before
    for that narrower case.
  - Does NOT invent a second session-identity resolution. `--restamp`
    resolves via `coordinator_core.session.core.resolve_session_id`, the
    same fleet-canonical ladder `op.py :: _receipt_session_id` reads —
    never a private env-var read.

Spec backlink: docs/plans/2026-09-18-doe-holds-no-scripts.md, chunk S1-C7.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from coordinator_core.ops.dispatch_emit.op import (
    ForeignEmissionError,
    ForeignSessionRestampError,
    InventoryPathConflictError,
    NoReceiptToRestampError,
    PathEscapeError,
    RestampParseError,
    QueuePlanConflictError,
    SizingPathConflictError,
    _dispatch_emit,
    restamp,
)
from coordinator_core.ops.dispatch_emit import emit as _emit
from coordinator_core.ops.dispatch_emit.admission import notice_line
from coordinator_core.ops.dispatch_emit.pipeline_contract import (
    PipelineEmitRefused,
    subject_key,
    subject_slug,
)
from coordinator_core.ops.dispatch_emit.pipeline_inputs import (
    STRUCTURED_SUFFIXES,
    read_structured_file,
    subjects_from_value,
)
from coordinator_core.ops.dispatch_emit.emit import ScriptOverCapError
from coordinator_core.ops.dispatch_emit.sibling_split import WidthOverCapError
from coordinator_core.ops.dispatch_emit.inventory_mint import (
    InventoryTooLargeError,
    NothingUnlandedError,
    earlier_outputs,
    last_minted_spine,
    part_run_id,
    part_script_name,
    spine_path_for,
)
from coordinator_core.ops.dispatch_emit.ask_contract import ASK_SOURCES, STOP_AFTER_CLEAR, STOP_AFTER_PLAN
from coordinator_core.ops.dispatch_emit.tranche_chain import stall_summary
from coordinator_core.ops.dispatch_emit.emission_receipt import receipt_unlanded
from coordinator_core.ops.dispatch_emit.run_id_occupancy import spent_run_reason
from coordinator_core.ops.dispatch_emit.sizing_fire import SizingFireRefused, SizingHandBack
from coordinator_core.ops.dispatch_emit.mark_landed import (
    NoEmbeddedCommitPhaseError,
    PhaseNotFoundError,
    mark_landed_and_restamp,
)
from coordinator_core.ops.dispatch_emit.grind_admission import NOT_ADMITTED_EXTRA_KEY
from coordinator_core.ops.dispatch_emit.queue_emit import QueuePathEscapeError
from coordinator_core.session.core import resolve_session_id
from coordinator_core.contract import grind_vocab

_REQUIRED_OUT_SUFFIX = ".workflow.mjs"

EXIT_OK = 0
EXIT_DATA_ERROR = 1
EXIT_USAGE = 2

# Exceptions `_dispatch_emit` and `restamp` raise as data/refusal errors —
# mapped to EXIT_DATA_ERROR, never re-derived here.
# A bare `ValueError` for a missing required param
# (e.g. `_dispatch_emit`'s `plan_path`/`output_path`/`profile_dir` checks)
# lands here as EXIT_DATA_ERROR even though this module's own pre-checks
# above return EXIT_USAGE for the identical logical error. Not reachable
# today (every required-param case is pre-checked before `_dispatch_emit`
# ever raises), but a future required param added on only one side would
# fire this latent taxonomy mismatch.
_DATA_ERRORS = (
    InventoryPathConflictError,
    QueuePlanConflictError,
    SizingPathConflictError,
    SizingFireRefused,
    PipelineEmitRefused,
    PathEscapeError,
    QueuePathEscapeError,
    ForeignEmissionError,
    NoReceiptToRestampError,
    ForeignSessionRestampError,
    ValueError,
)


class _ProfileDirUnresolved(Exception):
    pass


#: machine-local key naming the box-terms file applied when --box-terms is not given.
BOX_TERMS_KEY = "dispatch.box_terms_path"

def _default_profile_dir(profile: str) -> str:
    from coordinator_core.resolve_coordinator_clone import (
        ResolveCoordinatorCloneError,
        resolve_content_root,
    )

    try:
        content_root = resolve_content_root()
    except ResolveCoordinatorCloneError as exc:
        raise _ProfileDirUnresolved(
            f"--profile-dir omitted and no coordinator content root resolved: {exc}"
        ) from exc
    profile_dir = Path(content_root) / "queue-profiles"
    if not (profile_dir / f"{profile}.yaml").is_file():
        raise _ProfileDirUnresolved(
            f"--profile-dir omitted and {profile_dir / (profile + '.yaml')} does not exist; "
            "pass --profile-dir <dir holding the profile>"
        )
    return str(profile_dir)


class _AskAction(argparse.Action):
    """First --ask sets `ask` as ever; each later one appends to `ask_repeats` (a bare repeat appends True)."""

    def __call__(self, parser, namespace, values, option_string=None):
        value = True if values is None else values
        namespace.ask_count = (getattr(namespace, "ask_count", 0) or 0) + 1
        if namespace.ask_count == 1:
            namespace.ask = value
            return
        repeats = list(getattr(namespace, "ask_repeats", None) or [])
        repeats.append(value)
        namespace.ask_repeats = repeats


class _TargetAction(argparse.Action):
    """Appends (index of the most recent --ask or None, raw VALUE) to `targets`; parsing is main()'s."""

    def __call__(self, parser, namespace, values, option_string=None):
        count = getattr(namespace, "ask_count", 0) or 0
        targets = list(getattr(namespace, "targets", None) or [])
        targets.append((count - 1 if count else None, values))
        namespace.targets = targets


def _parse_target(raw: str) -> "tuple[str, str]":
    """`web` | `repo=PATH` | `local=PROBE` to (target, ref); ValueError when it is none of those."""
    from coordinator_core.ops import _research_contract as rc

    kind, sep, ref = raw.partition("=")
    if kind not in rc.SCOUT_TARGETS:
        raise ValueError(f"--target {raw!r} is not web, repo=PATH or local=PROBE")
    if kind == "web":
        if sep:
            raise ValueError(f"--target {raw!r}: web takes no value")
        return "web", ""
    ref = ref.strip()
    if not ref or "\n" in ref:
        raise ValueError(f"--target {raw!r}: {kind}= needs one non-empty line")
    return kind, ref


def _research_multi_ask_refusal(args: argparse.Namespace) -> "Optional[str]":
    """One-fact usage refusal for the repeatable --ask / --target / --split / --combine flags, else None."""
    repeats = args.ask_repeats or []
    targets = args.targets or []
    mode = args.scout_mode
    if not (repeats or targets or mode):
        return None
    if not args.research:
        used = [
            flag
            for flag, on in (("repeated --ask", repeats), ("--target", targets), ("--split/--combine", mode))
            if on
        ]
        return f"{', '.join(used)} requires --research"
    if any(r is True for r in repeats) or args.ask is True:
        return "a repeated --ask needs PROMPT"
    if any(i is None for i, _ in targets):
        return "--target needs a preceding --ask"
    if len(set(targets)) != len(targets):
        return "--target repeated with an identical value for one --ask"
    for _, raw in targets:
        try:
            _parse_target(raw)
        except ValueError as exc:
            return str(exc)
    if any(item.partition("=")[0] == "questions" for item in (args.list or [])):
        return "--list questions= cannot combine with repeated --ask or --target"
    return None


def _scout_questions(args: argparse.Namespace) -> "list[dict]":
    """The [{text, targets}] of every --ask in order; targets are `web` | `repo:PATH` | `local:PROBE[:ARG]` strings, `["web"]` when untargeted."""
    from coordinator_core.ops import _research_contract as rc

    texts = [args.ask, *(args.ask_repeats or [])]
    bound: "dict[int, list[str]]" = {}
    for i, raw in args.targets or []:
        kind, ref = _parse_target(raw)
        bound.setdefault(i, []).append(kind if kind == "web" else f"{kind}{rc.TARGET_ENTRY_SEP}{ref}")
    return [{"text": text, "targets": bound.get(n) or ["web"]} for n, text in enumerate(texts)]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="emit-dispatch-workflow",
        description=(
            "Emit one plan's task-spine as a fireable Workflow script, or "
            "re-stamp / fire an already-emitted one. Thin CLI over "
            "dispatch.emit."
        ),
        epilog=(
            "leading-flag subcommands (must be the first argument; each has its own flags):\n"
            "  --retest-targeted (--from-task-output PATH | --params-file PATH) [--tests FILE]...\n"
            "      [--repo-root DIR] [--poll [--wait]] [--isolated-export]\n"
            "      re-run the failing targeted tests of a run\n"
            "  --select-tests --base REV --surface PATH... [--passed-at JSON] [--repo-root DIR]\n"
            "      select the tests a diff touches"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--plan", default=None, help="plan file to read the task spine from")
    parser.add_argument(
        "--inventory",
        default=None,
        help="mise-inventory record to mint a spine FROM first, then emit",
    )
    parser.add_argument(
        "--ask",
        nargs="?",
        const=True,
        default=None,
        action=_AskAction,
        metavar="PROMPT",
        help="emit one in-session Workflow from a raw ask (PROMPT), or from an "
        "existing sizing with --sizing; repeats under --research, one scout question each",
    )
    parser.add_argument(
        "--target",
        action=_TargetAction,
        dest="targets",
        default=None,
        metavar="web|repo=PATH|local=PROBE",
        help="research route: a target of the --ask it follows; repeats to mix targets (default web)",
    )
    scout_mode = parser.add_mutually_exclusive_group()
    scout_mode.add_argument(
        "--split",
        dest="scout_mode",
        action="store_const",
        const="split",
        default=None,
        help="research route: one scout per --ask question (default)",
    )
    scout_mode.add_argument(
        "--combine",
        dest="scout_mode",
        action="store_const",
        const="combine",
        help="research route: one scout over every --ask question",
    )
    parser.add_argument(
        "--fanout",
        choices=("auto", "split"),
        default=None,
        help="pipeline and research routes: auto groups small fan-out units two per agent (default); "
        "split keeps one agent per unit",
    )
    parser.add_argument(
        "--sizing",
        default=None,
        help="existing sizing under state/sizings/; the same entry as --ask --sizing",
    )
    parser.add_argument(
        "--baton",
        default=None,
        metavar="PATH",
        help="existing baton under state/handoffs/ to join the sizing to (--ask/--sizing only)",
    )
    parser.add_argument(
        "--deliverable-id",
        default=None,
        metavar="ID",
        help="deliverable id the baton and sizing share (--ask/--sizing only)",
    )
    parser.add_argument(
        "--writes",
        action="append",
        default=None,
        metavar="PATH",
        help="a file in the ask's footprint (repeatable; --ask/--sizing only); "
        "a path in a sibling checkout is a cross-repo write (see --cross-repo-approved); "
        "a path outside every checkout is refused at emit",
    )
    parser.add_argument(
        "--restamp",
        default=None,
        metavar="SCRIPT",
        help="re-stamp an emission receipt's sha256 over SCRIPT after a deliberate edit",
    )
    parser.add_argument(
        "--resume-from",
        default=None,
        metavar="CONTINUANCE",
        help="re-emit every lane inventory beside a mise continuance record "
        "(state/mise-inventory/<run-id>-continuance.md), leaving out each row whose "
        "plan spine row is already coded; --out is the base, each lane writes "
        "<base>-<lane>.workflow.mjs",
    )
    parser.add_argument(
        "--only-incomplete",
        default=None,
        metavar="RUN_FILE",
        help="with --plan: re-emit only the rows no `checkpoint(wave N): ... \u2014 ids` "
        "commit subject in RUN_FILE (a path to a git log dump or a run's task output) "
        "names as landed; "
        "edges onto landed rows count as satisfied",
    )
    parser.add_argument(
        "--only",
        default=None,
        metavar="ROW[,ROW...]",
        help="with --only-incomplete: restrict the re-emit to these incomplete rows; every other "
        "incomplete row is held out. Exclusive of --hold",
    )
    parser.add_argument(
        "--exact-test",
        dest="exact_tests",
        action="append",
        default=[],
        metavar="PATH-OR-NODE",
        help="one test file or pytest node id of the run's exact test list (repeatable); "
        "dispatch.emit validates it before anything is minted and every test leg obeys it",
    )
    parser.add_argument(
        "--pin-blob",
        dest="pin_blob",
        action="append",
        default=[],
        metavar="PATH=SHA",
        help="refuse the emit unless the working-tree file at PATH hashes to the git blob SHA "
        "(7+ hex characters; repeatable); the emitter never reads pinned content out of git",
    )
    parser.add_argument(
        "--hold",
        default=None,
        metavar="ROW[,ROW...]",
        help="with --plan: leave these rows, and every row depending on one, out of the waves "
        "without touching the plan; the digest lists them incomplete. Needs --hold-reason. "
        "Re-emit with --only-incomplete once the hold clears",
    )
    parser.add_argument(
        "--hold-reason",
        default=None,
        metavar="TEXT",
        help="why the --hold rows wait; recorded in the .emitted.json receipt and the digest",
    )
    parser.add_argument(
        "--review-only",
        nargs="?",
        const="",
        default=None,
        metavar="RUN_TEXT",
        help="with --plan or --inventory, and --run-base: emit a script that only reviews and tests the rows "
        "named by --rows and by RUN_TEXT's `checkpoint(wave N): ... — ids` subjects; with neither, "
        "the plan's `coded` rows (--inventory requires one of the two). Reviews the diff from --run-base to the worktree; "
        "no row, commit or push step is emitted",
    )
    parser.add_argument(
        "--rows",
        action="append",
        default=None,
        metavar="IDS",
        help="with --review-only: comma-separated row ids to review (e.g. C1,C2); repeatable; coded rows allowed",
    )
    parser.add_argument(
        "--run-base",
        default=None,
        metavar="SHA",
        help="with --review-only: the run's base commit (7-40 lowercase hex digits)",
    )
    parser.add_argument(
        "--reverify-delivery",
        default=None,
        metavar="RUN_RECORD",
        help="with --plan (--out defaults to <plan>.workflow.mjs beside the plan): "
        "emit a one-stage script re-running only the delivery verifier at HEAD "
        "over RUN_RECORD's frozen delivery FAIL; record its result with "
        "`python -m coordinator_core.ops.dispatch_emit.reverify_delivery record`; "
        "an empty value resolves the record a warp run leaves at "
        ".coordinator-local/subagent-share/*/*.review-wave-bookkeeping.md whose plan_id matches",
    )
    parser.add_argument(
        "--rejudge",
        action="store_true",
        help="with --plan and --out: emit a script firing only the criterion judge at HEAD over the "
        "plan's stamped unmet review_stamp criterion, or, for a plan with no review_stamp and every "
        "row coded, over its exit criterion; record its result with "
        "`python -m coordinator_core.ops.dispatch_emit.reverify_delivery record --result-json <task output>`, "
        "then `review-stamp.py rejudge --plan <plan>` (unmet stamp) or `review-stamp.py mint --plan <plan>` (no stamp)",
    )
    parser.add_argument(
        "--review-record", help="exact bookkeeping record to bind a final-tree --rejudge verdict",
    )
    parser.add_argument(
        "--as-agent-brief",
        action="store_true",
        help="with --rejudge: print the criterion judge as {agent_type, model, prompt, schema, ident} "
        "JSON for an Agent-tool dispatch instead of emitting a Workflow script; record the judge's "
        "returned JSON with `reverify_delivery record --judge-json <f> --ident <f>`",
    )
    parser.add_argument(
        "--mark-landed",
        dest="mark_landed_phase",
        default=None,
        metavar="PHASE_TITLE",
        help="resume a halted commit phase: splice its `phase: 'PHASE_TITLE...'` "
        "step to a literal `COMMIT-LANDED <sha>` and re-stamp -- requires "
        "--sha and a positional SCRIPT",
    )
    parser.add_argument(
        "--sha",
        default=None,
        help="commit sha to mark as landed (with --mark-landed)",
    )
    parser.add_argument(
        "script_positional",
        nargs="?",
        metavar="SCRIPT",
        help="the emitted script to edit, with --mark-landed",
    )
    parser.add_argument("--out", dest="out_path", default=None, help="path to write the emitted .mjs script to; when the script splits, parts are written as <run_id>-pN siblings and --out is reported as ignored")
    parser.add_argument(
        "--queue",
        action="append",
        default=None,
        help="a queue directory (repeatable) -- the queue route, exclusive of --plan/--inventory",
    )
    parser.add_argument("--profile", default=None, help="queue-grind profile name (queue route)")
    parser.add_argument(
        "--profile-dir",
        default=None,
        help="directory <profile>.yaml lives under (queue route; default: "
        "<coordinator content root>/queue-profiles)",
    )
    parser.add_argument(
        "--appetite",
        default="standard",
        choices=sorted(grind_vocab.APPETITE_PRESETS),
        help="queue-grind appetite preset (queue route; default: standard)",
    )
    parser.add_argument(
        "--repo",
        dest="repo_dir",
        default=None,
        help="run as if from this repo's root: relative paths resolve against it and "
        "--repo-root defaults to it (no cd needed from a foreign cwd)",
    )
    parser.add_argument(
        "--where", default=None, metavar="JSON", help="where override, JSON DNF (queue route)"
    )
    parser.add_argument(
        "--where-file",
        default=None,
        metavar="PATH",
        help="where override, read as JSON DNF from PATH (queue route, exclusive of --where)",
    )
    parser.add_argument(
        "--max-rows",
        dest="max_rows",
        default=None,
        type=int,
        help="refuse an --inventory minting more live rows than this (default 100)",
    )
    parser.add_argument(
        "--row-budget",
        "--tranche",
        dest="row_budget",
        default=None,
        type=int,
        help="--inventory: emit the next whole plans (dependency order) fitting N rows "
        "instead of refusing; the rest are reported as deferred",
    )
    parser.add_argument("--limit", default=None, type=int, help="limit override (queue route)")
    parser.add_argument(
        "--budget-tokens",
        dest="budget_tokens",
        default=None,
        type=int,
        help="budget_tokens override (queue route)",
    )
    parser.add_argument(
        "--lanes",
        action="store_true",
        help="with --inventory: partition into write-disjoint lanes and byte-bounded "
        "parts, pin <run-id>.lanes.json, and emit one script per ready part",
    )
    parser.add_argument(
        "--part", default=None, help="with --lanes: emit only this part (refuses when not ready)"
    )
    parser.add_argument(
        "--lane-count",
        dest="lane_count",
        default=None,
        type=int,
        help="with --lanes: concurrent lane count when the lane map is first written (default 3)",
    )
    parser.add_argument(
        "--hot-files",
        dest="hot_files",
        default=None,
        type=int,
        help="with --lanes: how many most-shared files form the hub lane (default 40)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="overwrite an --out path already holding a different session's emission",
    )
    parser.add_argument(
        "--cross-repo-approved",
        action="store_true",
        help="plan/ask route: the PM approved this run's sibling-repo writes (the "
        "approve_cross_repo_write touchpoint); implied on a remote venue",
    )
    parser.add_argument(
        "--chatty",
        action="store_true",
        help="plan/ask route: compose an opt-in chatty workflow (roster, mailbox briefs, overseer wake stage)",
    )
    parser.add_argument(
        "--fire",
        action="store_true",
        help="fire the emitted script via workflow.fire after a successful emit",
    )
    parser.add_argument(
        "--expect-script-sha256",
        dest="expect_script_sha256",
        default=None,
        metavar="HEX",
        help="with --fire: refuse to fire unless the emitted script's sha256 equals HEX; "
        "with --fire-script: refuse unless the script on disk hashes to HEX",
    )
    parser.add_argument(
        "--fire-script",
        dest="fire_script",
        default=None,
        metavar="PATH",
        help="fire an already-emitted script (no emit) after its on-disk sha256 matches "
        "--expect-script-sha256, which this requires",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="repo root anchoring the op's containment/prompt resolution (default: the "
        "queue route derives one by walking up from cwd to the nearest .git; the "
        "plan/inventory route stays unanchored unless given explicitly)",
    )
    parser.add_argument(
        "--box-terms",
        dest="box_terms_path",
        default=None,
        metavar="FILE",
        help="the box's binding constraints, plain text one term per line; appended to every "
        "dispatched brief as `Box terms (from the driver; binding)` and recorded in the "
        "emission receipt and the plan script's meta.boxTerms (default: the file named by "
        "machine-local dispatch.box_terms_path)",
    )
    parser.add_argument(
        "--stage-model",
        action="append",
        default=None,
        metavar="KIND=MODEL",
        help="run one grind stage on a different model (repeatable; queue route), "
        "e.g. triage=haiku",
    )
    parser.add_argument(
        "--preamble",
        dest="preamble_path",
        default=None,
        metavar="FILE",
        help="a run-wide posture block rendered once into every executor "
        "prompt this emission composes; its path and sha256 are recorded in the "
        "emission receipt",
    )
    parser.add_argument(
        "--pipeline",
        default=None,
        metavar="NAME",
        help="pipeline route: emit the named manifest-driven pipeline over the --brief file path "
        "and --subjects; emit-only, exclusive of every other route selector",
    )
    parser.add_argument(
        "--brief", default=None, metavar="PATH",
        help="pipeline route: path to the brief file (repo-relative or absolute; must exist); "
        "ask route: inline EM brief text prefixed to every composed prompt",
    )
    parser.add_argument(
        "--brief-file", default=None, metavar="PATH",
        help="ask route: file holding the EM brief (exclusive of --brief); repo-relative file inside the repo only",
    )
    parser.add_argument(
        "--all-of-pm-ask",
        action="store_true",
        help="ask route: the final ledger checker holds every PM requirement mandatory "
        "(also settable mid-run: coordinator-invoke workflow.revise)",
    )
    parser.add_argument(
        "--subjects",
        default=None,
        metavar="VALUE",
        help="pipeline route: a file of subject keys (one per line, # comments), a comma list, or a "
        ".json/.yaml/.yml file holding a subjects list (strings or objects) or a research spec "
        "(subjects plus topics, which become each subject's verifiers)",
    )
    parser.add_argument(
        "--list",
        action="append",
        default=None,
        metavar="NAME=a,b,c",
        help="pipeline route: a manifest input list (repeatable); NAME=@FILE reads a JSON/YAML list; "
        "a roster entry is slug=agent_type",
    )
    parser.add_argument(
        "--scratch-dir", default=None, metavar="PATH", help="pipeline route: repo-relative scratch dir"
    )
    parser.add_argument(
        "--local-only",
        dest="local_only",
        action="store_true",
        help="research route: scratch and archive under machine-local research.local_root, outside "
        "every git checkout; research.close commits nothing (vendor code that may enter no repo)",
    )
    parser.add_argument(
        "--permanence",
        choices=("working", "permanent"),
        default=None,
        help="research route: permanent asks research.close to promote the run into the repo's "
        "permanent_root.<audience> (needs --audience or a sizing research.audience); working is the default",
    )
    parser.add_argument(
        "--audience",
        choices=("client", "internal"),
        default=None,
        help="research route: the audience whose permanent_root a permanent run lands under",
    )
    parser.add_argument(
        "--from-sizing",
        dest="from_sizing",
        default=None,
        metavar="PATH",
        help="research route: emit the research pipelines the sizing's research block shapes to; "
        "emit-only, exclusive of every other route selector. Takes --list and --flag to override "
        "a pipeline's derived inputs (e.g. --flag compare=true), plus --context and --scratch-dir",
    )
    parser.add_argument(
        "--per-group",
        dest="per_group",
        action="store_true",
        help="with --from-sizing: emit one independently fireable research run per notebooklm target "
        "(own run id, close and trail), in sizing target order; one run line per group on stderr",
    )
    parser.add_argument(
        "--group",
        dest="group_refs",
        action="append",
        default=None,
        metavar="REF",
        help="with --from-sizing: emit only the group whose notebooklm target ref is REF "
        "(repeatable; implies --per-group)",
    )
    parser.add_argument(
        "--stop-after",
        dest="stop_after",
        choices=[STOP_AFTER_PLAN, STOP_AFTER_CLEAR],
        default=None,
        help="ask route: end the emitted script at the plan wave (no stage/execute/review); "
        "'none' clears a recorded stop on a resume; --ask/--sizing only",
    )
    parser.add_argument(
        "--ask-source",
        dest="ask_source",
        choices=list(ASK_SOURCES),
        default=None,
        help="ask route: 'pm' marks the --ask text as the PM's words, verified against the "
        "session's recorded turns (refused when none matches, flagged when no log resolves); "
        "'relayed' or absent: an agent's text, kept under its own heading; --ask only",
    )
    parser.add_argument(
        "--research",
        action="store_true",
        help="with --ask PROMPT: the scouts express lane -- write the ask to the run's record directory (state/warp/<run_id>/ask.md) and "
        "emit the scouts pipeline over it; repeat --ask for one scout question each, bind --target "
        "web|repo=PATH|local=PROBE to the --ask it follows, and pick --split (default) or --combine",
    )
    parser.add_argument(
        "--slug",
        default=None,
        metavar="SLUG",
        help="research route: the topic slug naming the run's archive and trail "
        "([a-z0-9-], at most 48 characters); default is cut from the ask",
    )
    parser.add_argument(
        "--context",
        action="append",
        default=None,
        metavar="FILE",
        help="research route: a non-corpus file every member reads first, named in the brief; "
        "ask route: a file every stage reads first (repeatable)",
    )
    parser.add_argument(
        "--resume-missing",
        action="store_true",
        help="pipeline route: re-emit only the fan-out elements whose expected output is missing or empty "
        "under --scratch-dir (resume after a usage-limit stop)",
    )
    parser.add_argument(
        "--labels",
        nargs="+",
        default=None,
        metavar="LABEL",
        help="pipeline route: spawn only the fan-out agents carrying these labels (e.g. readers:2), "
        "even when their output exists; every other fan-out agent is not spawned",
    )
    parser.add_argument(
        "--validator",
        default=None,
        metavar="CMD",
        help="pipeline route: a one-line validator command; every manifest stage naming {{validator}} "
        "is emitted (per batch when it fans over a list) and filled with it; refused when no stage names it",
    )
    parser.add_argument(
        "--sibling",
        type=int,
        default=None,
        metavar="N",
        help="plan route: when the plan is wider than the per-workflow cap, emit only sibling N "
        "of the split (re-emit a later stage at fire time, admitted afresh)",
    )
    parser.add_argument(
        "--merge-digests",
        nargs="+",
        default=None,
        metavar="MANIFEST DIGEST",
        help="merge sibling wake digests into one: the sibling manifest JSON, then one "
        "<sibling-id>=<digest.json> per sibling; prints the merged digest",
    )
    parser.add_argument(
        "--flag",
        action="append",
        default=None,
        metavar="NAME=VALUE",
        help="pipeline route: a manifest flag (repeatable)",
    )
    parser.set_defaults(ask_repeats=None, ask_count=0)
    return parser


def _load_subjects(value: str) -> "list":
    """Subject keys or objects: a keys file (one per line), a comma list, or a JSON/YAML subjects list or spec."""
    path = Path(value)
    if path.is_file() and path.suffix.lower() in STRUCTURED_SUFFIXES:
        subjects = subjects_from_value(read_structured_file(path), base=path.parent)
    else:
        raw = path.read_text(encoding="utf-8").splitlines() if path.is_file() else value.split(",")
        subjects = [k.strip() for line in raw for k in [line.split("#", 1)[0]] if k.strip()]
    if not subjects:
        raise PipelineEmitRefused([f"--subjects yields no subjects: {value}"])
    keys = [
        subject_key(s) for s in subjects
        if isinstance(s, str) or (isinstance(s, dict) and isinstance(s.get("subject"), str))
    ]
    if len({subject_slug(k) for k in keys}) != len(keys):
        raise PipelineEmitRefused(
            ["--subjects has duplicate (or slug-colliding) keys; scratch dirs would collide"]
        )
    return subjects


def _parse_lists(items: "list[str]") -> "dict[str, list]":
    lists: "dict[str, list]" = {}
    for item in items:
        name, sep, value = item.partition("=")
        if not sep or not name or not value:
            raise PipelineEmitRefused([f"--list {item!r} is not NAME=a,b,c or NAME=@FILE"])
        if value.startswith("@"):
            loaded = read_structured_file(Path(value[1:]))
            if not isinstance(loaded, list):
                raise PipelineEmitRefused([f"--list {name}: {value[1:]} must hold a list"])
            lists[name] = loaded
        else:
            lists[name] = [v.strip() for v in value.split(",") if v.strip()]
    return lists


def _parse_flags(items: "list[str]") -> "dict[str, str]":
    flags: "dict[str, str]" = {}
    for item in items:
        name, sep, value = item.partition("=")
        if not sep or not name:
            raise PipelineEmitRefused([f"--flag {item!r} is not NAME=VALUE"])
        flags[name] = value
    return flags


def _context_precheck(root: Path, params: dict, *, brief_file, context) -> "list[dict]":
    """Admit the brief/context paths under the session id the emit reads from the SAME ``params``."""
    from coordinator_core.ops.dispatch_emit.ask_brief import check_em_brief_paths
    from coordinator_core.ops.dispatch_emit.emission_receipt import _receipt_session_id

    return check_em_brief_paths(
        root, brief_file=brief_file, context=context, session_id=_receipt_session_id(params),
    )


def _recorded_sizing_context(sizing: str, repo_root_arg: "Optional[str]") -> "tuple[str, ...]":
    """The context paths a recorded sizing's EM brief names; () when the sizing is unreadable (emit refuses it)."""
    try:
        from coordinator_core.ops.dispatch_emit.run_token import normalize_sizing_rel
        from coordinator_core.ops.dispatch_emit.sizing_fire import load_sizing
        from coordinator_core.ops.sizing_intake_contract import read_em_context_paths

        root = Path(repo_root_arg).resolve() if repo_root_arg else (_default_repo_root_from_cwd() or Path.cwd())
        return read_em_context_paths(load_sizing(root, normalize_sizing_rel(root, sizing)))
    except (OSError, ValueError, KeyError, TypeError):
        return ()


def _default_repo_root_from_cwd() -> "Optional[Path]":
    try:
        here = Path.cwd()
    except OSError:
        return None
    for candidate in (here, *here.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def _do_mark_landed(script_arg: "Optional[str]", phase_title: str, sha: "Optional[str]") -> int:
    if not script_arg:
        print(
            "emit-dispatch-workflow: ERROR — --mark-landed requires a positional "
            "SCRIPT argument",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if not sha:
        print(
            "emit-dispatch-workflow: ERROR — --mark-landed requires --sha",
            file=sys.stderr,
        )
        return EXIT_USAGE
    session_id = resolve_session_id() or ""
    try:
        receipt = mark_landed_and_restamp(Path(script_arg), phase_title, sha, session_id)
    except (
        NoEmbeddedCommitPhaseError,
        PhaseNotFoundError,
        NoReceiptToRestampError,
        ForeignSessionRestampError,
        RestampParseError,
    ) as exc:
        print(f"emit-dispatch-workflow: ERROR — {exc}", file=sys.stderr)
        return EXIT_DATA_ERROR
    except OSError as exc:
        print(f"emit-dispatch-workflow: ERROR — cannot read/write {script_arg!r}: {exc}",
              file=sys.stderr)
        return EXIT_DATA_ERROR
    print(json.dumps(receipt, indent=2, sort_keys=True))
    return EXIT_OK


def _do_restamp(script_arg: str) -> int:
    session_id = resolve_session_id() or ""
    try:
        receipt = restamp(Path(script_arg), session_id)
    except (NoReceiptToRestampError, ForeignSessionRestampError, RestampParseError) as exc:
        print(f"emit-dispatch-workflow: ERROR — {exc}", file=sys.stderr)
        return EXIT_DATA_ERROR
    print(json.dumps(receipt, indent=2, sort_keys=True))
    return EXIT_OK


def _print_workflow_invocation(
    result: dict,
    *,
    is_queue_route: bool,
    profile_dir: "Optional[str]" = None,
    repo_root: "Optional[Path]" = None,
) -> None:
    """Print the exact ``Workflow({...})`` call to make against the just-
    written script, to stderr, on EVERY route.

    the skills that document this emitter claim it prints this
    invocation. It printed nothing at all on the queue route -- the only
    way to find the required fire-time args (``run_stamp``, ``script_path``,
    ``profile_dir``, ``repo_root``, per ``grind_compose._FIRE_ARGS_CHECK``) was to read the
    emitted script's own guard. This runs unconditionally after a successful
    emit, on both routes, so the printed line is never route-dependent.

    The queue route's ``run_stamp`` is a fire-time run id, never part of the
    emitted script or its digest, so the printed call carries the UTC instant
    of this print: a paste-ready call, not a placeholder to hand-fill. The
    clock is read here, in the CLI, never in the emitter.
    """
    script_path = result.get("path")
    if not script_path:
        return
    if is_queue_route:
        run_stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        token_arg = ""
        if repo_root is not None:
            from coordinator_core.ops.dispatch_emit import run_token

            try:
                token = run_token.mint(repo_root, run_stamp, str(script_path), kind="grind")
                token_arg = f", run_token: '{token}'"
            except (OSError, ValueError):
                pass  # no token: the grind hands its finished rows back uncommitted
        print(
            "\n  Workflow({ scriptPath: "
            f"{json.dumps(script_path)}, args: {{ run_stamp: '{run_stamp}', "
            f"script_path: {json.dumps(script_path)}, profile_dir: "
            f"{json.dumps(profile_dir)}, repo_root: "
            f"{json.dumps(repo_root.as_posix() if repo_root else None)}{token_arg} }} }})",
            file=sys.stderr,
        )
    else:
        fire_args = result.get("fire_args")
        if fire_args:
            print(
                f"\n  Workflow({{ scriptPath: {json.dumps(script_path)}, args: "
                f"{json.dumps(fire_args)} }})",
                file=sys.stderr,
            )
        else:
            print(
                f"\n  Workflow({{ scriptPath: {json.dumps(script_path)} }})   # no args",
                file=sys.stderr,
            )


def _print_accounting(accounting: "Optional[dict]", landed_reconciled: "Optional[dict]") -> None:
    """Print the inventory accounting summary and one `edited` line per plan file to stderr.

    A reply with no `inventory_accounting` (a non-inventory or review-only emit) prints the
    `edited` lines alone, so a plan edit is never silent."""
    from coordinator_core.ops.dispatch_emit import inventory_accounting

    landed = landed_reconciled or {}
    if accounting:
        lines = inventory_accounting.summary_lines(accounting, landed)
    else:
        lines = [f"edited {plan}: {', '.join(rows)} -> coded" for plan, rows in landed.items()]
    for line in lines:
        print(f"emit-dispatch-workflow: {line}" if not line.startswith(" ") else line, file=sys.stderr)


def _merge_landed(results: "list[dict]") -> dict:
    """Union the parts' `landed_reconciled` maps: plan path to its row ids, order kept, no repeats."""
    merged: "dict[str, list]" = {}
    for result in results:
        for plan, rows in (result.get("landed_reconciled") or {}).items():
            bucket = merged.setdefault(plan, [])
            bucket.extend(r for r in rows if r not in bucket)
    return merged


def _live_stem(name: str) -> str:
    for suffix in (".spine.workflow.mjs", ".workflow.mjs", ".spine.md"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _superseding_live_stem(stem: str, live_stems: "set[str]") -> "Optional[str]":
    """A live stem that replaces an orphan spine's run: its whole run when the orphan is one of
    that run's `-pN` parts, or the parts' split run when the orphan is the unsplit whole."""
    for live_stem in sorted(live_stems):
        if live_stem == stem:
            continue
        if re.fullmatch(re.escape(live_stem) + r"-p\d+", stem) or re.fullmatch(re.escape(stem) + r"-p\d+", live_stem):
            return live_stem
    return None


def _clear_earlier_outputs(inventory_path: str, live: "list[Path]") -> None:
    """Delete this inventory's regenerable spine and script files that this emit did not write.

    Matches only `earlier_outputs` names (this run id, its tranches and parts) beside the
    record; tranche records are inputs and are named, never deleted. A script whose receipt
    is unlanded, or whose run id is spent (`spent_run_reason`), is kept with its spine. A
    scriptless unspent spine is removed only when a live output of this emit supersedes its
    run (same run split into parts, or parts re-emitted whole); otherwise it is kept. Age is
    never evidence."""
    keep = {p.resolve() for p in live}
    derived, records = earlier_outputs(Path(inventory_path))
    suffix = ".workflow.mjs"
    for stale in derived:
        if stale.resolve() in keep or not stale.name.endswith(suffix) or stale.name.endswith(".spine.workflow.mjs"):
            continue
        spent = spent_run_reason(stale)
        if spent or receipt_unlanded(stale):
            keep.add(stale.resolve())
            keep.add(stale.with_name(stale.name[: -len(suffix)] + ".spine.md").resolve())
            print(
                f"emit-dispatch-workflow: kept spent part {stale} ({spent})"
                if spent
                else f"emit-dispatch-workflow: kept unlanded part {stale} (its receipt carries no landed stamp)",
                file=sys.stderr,
            )
    spine_suffix = ".spine.md"
    live_stems = {_live_stem(p.name) for p in live}
    for stale in derived:
        if stale.resolve() in keep or not stale.name.endswith(spine_suffix):
            continue
        script = stale.with_name(stale.name[: -len(spine_suffix)] + suffix)
        if not script.exists() and not spent_run_reason(script):
            superseded = _superseding_live_stem(stale.name[: -len(spine_suffix)], live_stems)
            if superseded:
                print(
                    f"emit-dispatch-workflow: removing orphan spine {stale} "
                    f"(superseded by this emit's live output {superseded})",
                    file=sys.stderr,
                )
                continue
            keep.add(stale.resolve())
            print(
                f"emit-dispatch-workflow: kept unlanded spine {stale} (no script and no landed stamp)",
                file=sys.stderr,
            )
    for stale in derived:
        if stale.resolve() in keep:
            continue
        try:
            stale.unlink()
        except OSError:
            print(f"emit-dispatch-workflow: could not remove stale {stale}", file=sys.stderr)
            continue
        print(f"emit-dispatch-workflow: removed stale earlier output {stale}", file=sys.stderr)
    if records:
        print(
            "emit-dispatch-workflow: earlier tranche records kept (inventory inputs): "
            + ", ".join(str(r) for r in records),
            file=sys.stderr,
        )


def _whole_set_eligible(params: dict, args) -> bool:
    """A default `--inventory` emit: no explicit `--tranche`, no review-only, no lanes."""
    return bool(args.inventory) and not (
        params.get("row_budget") is not None or params.get("review_only_rows") or args.lanes
    )


def _whole_set_part_count(params: dict, args) -> "Optional[int]":
    """Part count for cutting the WHOLE live set of a default `--inventory` emit that exceeds
    the run row cap; None keeps the single-run / tranche path. Called only after the op reports
    the set over the cap, so a set that fits mints once. An unreadable or malformed record is
    left to that path to refuse."""
    from coordinator_core.ops.dispatch_emit import op as _op
    from coordinator_core.ops.dispatch_emit.inventory_mint import (
        DEFAULT_MAX_INVENTORY_ROWS,
        InventoryMintError,
        whole_set_part_count,
    )

    if not _whole_set_eligible(params, args):
        return None
    try:
        return whole_set_part_count(
            params["inventory_path"],
            params.get("max_rows") or DEFAULT_MAX_INVENTORY_ROWS,
            _op.DEFAULT_TRANCHE_ROW_BUDGET,
            skip_landed=bool(params.get("skip_landed")),
        )
    except (InventoryMintError, OSError):
        return None


def _lone_row_error(row_order: list, index: int, part_over: "ScriptOverCapError", item_order: "Optional[list]" = None) -> Exception:
    """The `InventoryPartError` for a part that is one row and still over the cap: no cut is finer."""
    from coordinator_core.ops.dispatch_emit.inventory_mint import InventoryPartError

    row = row_order[index - 1] if 0 < index <= len(row_order) else "?"
    item = f" (plan item {item_order[index - 1]})" if item_order and 0 < index <= len(item_order) else ""
    return InventoryPartError(
        f"no supported split exists: row {row} alone composes to {part_over.script_size} bytes{item}, "
        f"over the {_emit._WORKFLOW_SCRIPT_BYTE_CAP}-byte Workflow script cap"
    )


def _emit_inventory_parts(
    params: dict,
    repo_root: "Optional[Path]",
    over: "Optional[ScriptOverCapError]",
    fire: bool,
    admission_record: dict,
    whole_set_count: "Optional[int]" = None,
) -> int:
    """Cut an inventory into whole-plan parts, each its own `<run_id>-pN` spine and
    `-pN.workflow.mjs` script. `over` (the script exceeded the byte cap) sets the first
    count; `whole_set_count` cuts a set over the row cap in one pass instead of tranches.
    The count grows until every part composes under both caps; each part's terminal commit
    fires the next."""
    from coordinator_core.ops.dispatch_emit import op as _op
    from coordinator_core.ops.dispatch_emit.inventory_mint import InventoryTooLargeError

    if over is not None:
        count = max(2, -(-over.script_size * 11 // (_emit._WORKFLOW_SCRIPT_BYTE_CAP * 10)))
        row_count = over.row_count
    else:
        count = whole_set_count
        row_count = None
        # A part is cut to the tranche budget, so it is a legal run whatever --max-rows said.
        params = {**params, "max_rows": max(_op.DEFAULT_TRANCHE_ROW_BUDGET, int(params.get("max_rows") or 0))}
    # Every part, and every retry at a higher count, cuts the ONE tranche record the
    # over-cap emit minted; re-minting per part numbered sibling parts t8/t9.
    tranche_record = getattr(over, "tranche_inventory", None)
    if tranche_record:
        params = {**params, "inventory_path": str(tranche_record)}
    from coordinator_core.ops.read_frontmatter_field import read_frontmatter_field

    # The spine run id is minted from this record, so the part scripts are named from the
    # same record (tranche suffix included): spine, script and run label share one stem.
    inventory = Path(params["inventory_path"])
    run_id = read_frontmatter_field(str(inventory), "run_id") or inventory.stem
    requested_out = params.get("output_path")
    out_dir = Path(requested_out).parent if requested_out else inventory.parent
    from coordinator_core.ops.dispatch_emit.inventory_mint import (
        InventoryMintError,
        InventoryPartError,
        placeable_items,
        placeable_rows,
    )

    try:
        item_order = placeable_items(params["inventory_path"], bool(params.get("skip_landed")))
        row_order = placeable_rows(params["inventory_path"], bool(params.get("skip_landed")))
    except (InventoryMintError, OSError):
        item_order = []
        row_order = []
    if item_order:
        count = min(count, len(item_order))
    by_row = False
    index = 0
    while True:
        results: list = []
        try:
            for index in range(1, count + 1):
                part_params = {
                    **params,
                    "inventory_part": [index, count, True] if by_row else [index, count],
                    "output_path": str(out_dir / part_script_name(run_id, index)),
                }
                part_result = _dispatch_emit(part_params, repo_root=repo_root)
                part_result["part"] = f"{index}/{count}"
                results.append(part_result)
            break
        except ScriptOverCapError as part_over:
            if by_row:
                if count >= len(row_order):
                    raise _lone_row_error(row_order, index, part_over) from part_over
                grown = -(-count * part_over.script_size // _emit._WORKFLOW_SCRIPT_BYTE_CAP)
                count = min(len(row_order), max(count + 1, grown))
            elif item_order and count >= len(item_order):
                if len(row_order) <= len(item_order):
                    raise _lone_row_error(row_order, index, part_over, item_order) from part_over
                # One plan item per part is not fine enough: cut between its rows.
                by_row = True
                count = len(item_order) + 1
            else:
                count += 1
        except InventoryTooLargeError:
            if over is not None or count >= 2 * whole_set_count:
                raise
            count += 1
    part_accountings = [r["inventory_accounting"] for r in results if r.get("inventory_accounting")]
    merged_accounting = None
    if part_accountings:
        from coordinator_core.ops.dispatch_emit import inventory_accounting

        merged_accounting = inventory_accounting.merge_parts(part_accountings)
    total = f" from {merged_accounting['inventory_rows']} inventory rows" if merged_accounting else ""
    if over is not None:
        print(
            f"emit-dispatch-workflow: inventory over the {_emit._WORKFLOW_SCRIPT_BYTE_CAP}-byte "
            f"Workflow script cap ({row_count} minted rows{total}); emitted {count} parts. "
            "Fire part 1; each part's terminal commit fires the next.",
            file=sys.stderr,
        )
    else:
        print(
            f"emit-dispatch-workflow: inventory{total} cut into {count} parts, predecessors first. "
            "Fire part 1; each part's terminal commit fires the next.",
            file=sys.stderr,
        )
    document = {"parts": results, "admission": admission_record}
    if requested_out:
        document["out_ignored"] = {"requested": requested_out, "parts": [r["path"] for r in results]}
        print(
            f"emit-dispatch-workflow: --out {requested_out} was not written: the inventory split "
            f"into {count} parts, named by run id {run_id}-pN beside it: "
            + ", ".join(r["path"] for r in results),
            file=sys.stderr,
        )
    if all(r.get("ok") for r in results):
        live = [Path(r["path"]) for r in results]
        live += [spine_path_for(inventory, part_run_id(run_id, i)) for i in range(1, count + 1)]
        _clear_earlier_outputs(str(inventory), live)
    _print_accounting(merged_accounting, _merge_landed(results))
    print(json.dumps(document, indent=2, sort_keys=True))
    for part_result in results:
        _print_workflow_invocation(part_result, is_queue_route=False, repo_root=repo_root)
    if fire:
        if not all(r.get("ok") for r in results):
            return EXIT_DATA_ERROR
        from coordinator_core.ops.dispatch_emit.op import guard_against_fired_drift

        first = results[0]
        guard_against_fired_drift(Path(first["path"]), first["sha256"])
        fire_record = _fire_or_hand_off(
            first["path"], cwd=str(repo_root) if repo_root else None, run_id=first.get("run_id"),
        )
        print(json.dumps({"fire": fire_record, "fired_part": first["part"]}, indent=2, sort_keys=True))
        return EXIT_OK
    return EXIT_OK if all(r.get("ok") for r in results) else EXIT_DATA_ERROR


def _sibling_out_path(out_path: str, index: int) -> str:
    out = Path(out_path)
    stem = out.name[: -len(_REQUIRED_OUT_SUFFIX)]
    return str(out.with_name(f"{stem}.sib{index}{_REQUIRED_OUT_SUFFIX}"))


def _merge_digests_main(items: "list[str]") -> int:
    from coordinator_core.ops.dispatch_emit.sibling_split import merge_digests

    try:
        manifest = json.loads(Path(items[0]).read_text(encoding="utf-8"))
        digests = {}
        for item in items[1:]:
            sib, _, path = item.partition("=")
            digests[sib] = json.loads(Path(path).read_text(encoding="utf-8"))
        merged = merge_digests(digests, manifest)
    except (OSError, ValueError, KeyError) as exc:
        print(f"emit-dispatch-workflow: ERROR — --merge-digests: {exc}", file=sys.stderr)
        return EXIT_DATA_ERROR
    print(json.dumps(merged, indent=2, sort_keys=True))
    return EXIT_OK


def _emit_sibling_workflows(
    params: dict,
    repo_root: "Optional[Path]",
    wide: WidthOverCapError,
    only: "Optional[int]",
    fire: bool,
    admission_record: dict,
) -> int:
    """Emit the plan as sibling workflow scripts (``sibling_split``), each admitted on its own,
    and print the manifest that fixes their firing order."""
    from coordinator_core.ops.dispatch_emit import admission
    from coordinator_core.ops.dispatch_emit.sibling_split import build_manifest, sibling_id, width_note
    from coordinator_core.telemetry import op_latency

    split = wide.split
    if fire:
        print(
            "emit-dispatch-workflow: ERROR — --fire fires one script; the plan was split into "
            f"{len(split.siblings)} siblings, none fired",
            file=sys.stderr,
        )
        return EXIT_DATA_ERROR
    if only is not None and not 1 <= only <= len(split.siblings):
        print(
            f"emit-dispatch-workflow: ERROR — --sibling {only} outside 1..{len(split.siblings)}",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if not params.get("output_path"):
        print("emit-dispatch-workflow: ERROR — a split plan needs --out (sibling scripts derive from it)", file=sys.stderr)
        return EXIT_USAGE
    all_ids = [r for sib in split.siblings for r in sib.rows]
    hold_allowed = op_latency.execution_route() != op_latency.WARM_SERVER
    results: dict = {}
    admissions: dict = {}
    paths = {sib.index: _sibling_out_path(params["output_path"], sib.index) for sib in split.siblings}
    for sib in split.siblings:
        if only is not None and sib.index != only:
            continue
        if sib.index != (only or 1):
            admissions[sibling_id(sib.index)] = admission.await_admission(Path.cwd(), hold_allowed=hold_allowed)
        else:
            admissions[sibling_id(sib.index)] = admission_record
        note = width_note(split, sib)
        sibling_params = {
            **params,
            "output_path": paths[sib.index],
            "sibling": {
                **note,
                "keep_rows": list(sib.rows),
                "terminal_commit": sib.carrier,
                "commit_scope": [r for r in all_ids if r not in sib.rows] if sib.carrier else [],
            },
        }
        results[sibling_id(sib.index)] = _dispatch_emit(sibling_params, repo_root=repo_root)
    manifest = build_manifest(split, plan_path=str(params.get("plan_path")), script_paths=paths)
    print(
        f"emit-dispatch-workflow: plan width {split.plan_width} exceeds the per-workflow cap "
        f"{split.cap}; {len(split.siblings)} sibling workflows in {len(split.stages)} stage(s), "
        f"achieved width {split.achieved_width}. Fire per the manifest.",
        file=sys.stderr,
    )
    print(
        json.dumps(
            {"manifest": manifest, "siblings": results, "admission": admissions},
            indent=2,
            sort_keys=True,
        )
    )
    for res in results.values():
        _print_workflow_invocation(res, is_queue_route=False, repo_root=repo_root)
    return EXIT_OK if all(r.get("ok") for r in results.values()) else EXIT_DATA_ERROR


def _lane_inventories(record: Path) -> "list[Path]":
    """The inventory records beside a continuance record: every `<run-id>*.md`
    in its directory carrying a `## Chunk table`, minus the record itself and
    the minted `.spine.md` files."""
    from coordinator_core.ops.read_frontmatter_field import read_frontmatter_field

    run_id = read_frontmatter_field(str(record), "run_id") or record.name.removesuffix(
        "-continuance.md"
    )
    lanes = []
    for candidate in sorted(record.parent.glob(f"{run_id}*.md")):
        if candidate == record or candidate.name.endswith(".spine.md"):
            continue
        try:
            if "## Chunk table" in candidate.read_text(encoding="utf-8"):
                lanes.append(candidate)
        except OSError:
            continue
    return lanes


def _do_resume(args: argparse.Namespace) -> int:
    record = Path(args.resume_from)
    if not record.is_file():
        print(f"emit-dispatch-workflow: ERROR — --resume-from {args.resume_from!r} is not a file", file=sys.stderr)
        return EXIT_DATA_ERROR
    lanes = _lane_inventories(record)
    if not lanes:
        print(
            f"emit-dispatch-workflow: ERROR — no lane inventory with a `## Chunk table` "
            f"beside {record.name}",
            file=sys.stderr,
        )
        return EXIT_DATA_ERROR
    repo_root = Path(args.repo_root).resolve() if args.repo_root else _default_repo_root_from_cwd()
    out = Path(args.out_path)
    base = out.name[: -len(_REQUIRED_OUT_SUFFIX)]
    run_prefix = record.name.removesuffix("-continuance.md")
    results = []
    for lane_path in lanes:
        lane = lane_path.stem.removeprefix(run_prefix).lstrip("-") or "main"
        lane_out = out.with_name(f"{base}-{lane}{_REQUIRED_OUT_SUFFIX}")
        params: dict = {
            "inventory_path": str(lane_path),
            "output_path": str(lane_out),
            "skip_landed": True,
            "force": args.force,
        }
        if repo_root is not None:
            params["inventory_repo_root"] = str(repo_root)
        try:
            result = _dispatch_emit(params, repo_root=repo_root)
        except NothingUnlandedError:
            results.append({"lane": lane, "nothing_unlanded": True})
            continue
        except _DATA_ERRORS as exc:
            print(f"emit-dispatch-workflow: ERROR — lane {lane}: {exc}", file=sys.stderr)
            return EXIT_DATA_ERROR
        result["lane"] = lane
        results.append(result)
    print(json.dumps({"lanes": results}, indent=2, sort_keys=True))
    for result in results:
        if "path" in result:
            _print_workflow_invocation(result, is_queue_route=False, repo_root=repo_root)
    return EXIT_OK if all(r.get("ok", True) for r in results) else EXIT_DATA_ERROR


def _incomplete_chunks_of(run_path: str) -> "Optional[frozenset]":
    """The task output's `incomplete_chunks` (at `params` or `params.run_outcome`), or None when
    `run_path` is not a task output carrying a list there (a git-log dump)."""
    from coordinator_core.ops.dispatch_emit.land_run import params_from_task_output

    try:
        params = params_from_task_output(run_path)
    except ValueError:
        return None
    for home in (params, params.get("run_outcome")):
        listed = home.get("incomplete_chunks") if isinstance(home, dict) else None
        if isinstance(listed, list):
            return frozenset(str(x) for x in listed)
    return None


_PYTEST_OWED_REASON_RE = re.compile(
    r"only coordinator:test-runner runs pytest|owed to coordinator:test-runner|check-test-suite-invocation"
)
_PYTEST_OWED_KINDS = frozenset({"partial", "gate_owed"})


def _deviation_lists(node: object, depth: int = 0):
    """Every ``deviations`` list a run digest carries, wherever the task-output envelope nests it."""
    if depth > 6:
        return
    if isinstance(node, dict):
        listed = node.get("deviations")
        if isinstance(listed, list):
            yield listed
        for value in node.values():
            if isinstance(value, (dict, list)):
                yield from _deviation_lists(value, depth + 1)
    elif isinstance(node, list):
        for value in node:
            if isinstance(value, (dict, list)):
                yield from _deviation_lists(value, depth + 1)


def _pytest_owed_rows_of(run_path: str) -> frozenset:
    """Rows the task output records as unfinished only because the guard refused the executor's own
    pytest run (or its acceptance is owed to the test-runner): the row's edits landed on disk, so a
    refire runs its tests in a test-runner leg. Empty for a git-log dump or an unreadable file."""
    try:
        data = json.loads(Path(run_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return frozenset()
    owed: set = set()
    for listed in _deviation_lists(data):
        for dev in listed:
            if not isinstance(dev, dict) or dev.get("kind") not in _PYTEST_OWED_KINDS:
                continue
            text = f"{dev.get('reason') or ''}\n{dev.get('anchor') or ''}"
            if isinstance(dev.get("chunk"), str) and _PYTEST_OWED_REASON_RE.search(text):
                owed.add(dev["chunk"])
    return frozenset(owed)


def _spine_rows_done_per_task_output(plan_path: str, run_path: str) -> frozenset:
    """Spine rows the task output's `incomplete_chunks` does not list; empty for a git-log dump or
    when the list names no row of this spine (coded stamps land on source plans, not the spine)."""
    from coordinator_core.ops.dispatch_emit.spine_read import SpineReadError, read_spine

    incomplete = _incomplete_chunks_of(run_path)
    if incomplete is None:
        return frozenset()
    try:
        ids = frozenset(r.id for r in read_spine(Path(plan_path)))
    except (OSError, SpineReadError):
        return frozenset()
    if not ids & incomplete:
        return frozenset()
    return ids - incomplete


def _task_output_row_ids(run_path: str) -> frozenset:
    """Every row id the task output's run outcome names (`incomplete_chunks` and
    `landed_chunks`, at `params` or `params.run_outcome`); empty when `run_path` is not a task
    output. These are the run's own rows: an unlanded strand of theirs is its own dirt."""
    from coordinator_core.ops.dispatch_emit.land_run import params_from_task_output

    try:
        params = params_from_task_output(run_path)
    except (OSError, ValueError):
        return frozenset()
    ids: set = set()
    for home in (params, params.get("run_outcome")):
        if not isinstance(home, dict):
            continue
        for key in ("incomplete_chunks", "landed_chunks"):
            listed = home.get(key)
            if isinstance(listed, list):
                ids.update(str(x) for x in listed)
    return frozenset(ids)


def _only_subset_holds(args, params: dict, repo_root) -> "Optional[str]":
    """Express ``--only`` as ``hold_rows`` over the other incomplete rows, or return the one-line
    refusal. Landed rows are the run text's plus the plan's checkpoint trailers, as ``emit_script``
    reckons them; ``emit_script`` re-reads the trailers, so this path pays that git read twice."""
    from coordinator_core.ops.dispatch_emit.emit import _spec_path_for_prompt, checkpoint_landed_state
    from coordinator_core.ops.dispatch_emit.op import _repo_root_for_plan
    from coordinator_core.ops.dispatch_emit.spine_read import SpineReadError, read_spine
    from coordinator_core.ops.dispatch_emit.wave_map import transitive_dependents

    named = {r.strip() for r in args.only.split(",") if r.strip()}
    if not named:
        return "--only names no row"
    try:
        spine = read_spine(Path(args.plan))
    except (OSError, SpineReadError) as exc:
        return str(exc)
    root = repo_root or _repo_root_for_plan(args.plan)
    landed = set(params.get("landed_rows") or ())
    if root is not None:
        landed |= checkpoint_landed_state(
            Path(root), _spec_path_for_prompt(Path(args.plan), root).as_posix()
        )[0]
    incomplete = {r.id for r in spine} - landed
    unknown = named - incomplete
    if unknown:
        return (
            f"--only row(s) {', '.join(sorted(unknown))} are not incomplete dispatchable rows of "
            f"{args.plan} (incomplete: {', '.join(sorted(incomplete)) or 'none'})"
        )
    others = incomplete - named
    if not others:
        return None
    blocked = transitive_dependents([r for r in spine if r.id in incomplete], others)
    stuck = sorted(named & set(blocked))
    if stuck:
        return (
            f"--only row(s) {', '.join(stuck)} depend on incomplete row(s) outside --only; "
            "name those rows too"
        )
    params["hold_rows"] = sorted(others)
    params["hold_reason"] = "outside the --only subset"
    return None


def _review_only_refusal(args) -> "Optional[str]":
    """The usage error for a bad ``--review-only``/``--run-base`` combination, or None."""
    if args.rows is not None and args.review_only is None:
        return "--rows is accepted only with --review-only; to restrict an --only-incomplete re-emit use --only"
    if args.only is not None:
        if not args.only_incomplete:
            return "--only is accepted only with --only-incomplete"
        if args.hold or args.hold_reason:
            return "--only is exclusive of --hold"
        if not args.plan or args.inventory or args.review_only is not None or args.sibling:
            return "--only applies to --plan alone"
    if args.review_only is None and args.run_base is None:
        return None
    if args.review_only is None or args.run_base is None:
        return "--review-only and --run-base are required together"
    if not args.plan and not args.inventory:
        return "--review-only is accepted only with --plan or --inventory"
    if args.plan and args.inventory:
        return "--review-only takes --plan or --inventory, not both"
    if not re.fullmatch(r"[0-9a-f]{7,40}", args.run_base):
        return f"--run-base {args.run_base!r} is not 7-40 lowercase hex digits"
    conflicts = [
        flag
        for flag, value in (
            ("--only-incomplete", args.only_incomplete),
            ("--resume-from", args.resume_from),
            ("--reverify-delivery", args.reverify_delivery is not None),
            ("--chatty", args.chatty),
            ("--row-budget", args.row_budget is not None),
            ("--lanes", args.lanes),
            ("--queue", args.queue),
            ("--profile", args.profile),
            ("--ask", args.ask is not None),
            ("--sizing", args.sizing),
            ("--pipeline", args.pipeline is not None),
        )
        if value
    ]
    if conflicts:
        return f"--review-only is exclusive of {', '.join(conflicts)}"
    return None


def _fire_or_hand_off(
    path: str, *, cwd: "Optional[str]", run_id: "Optional[str]", expected: "Optional[str]" = None,
) -> dict:
    """Fire with the requested digest or resolve the ordinary native handoff."""
    from coordinator_core.ops.workflow_fire import native_route
    from coordinator_core.ops.workflow_fire.fire import fire_workflow

    if expected is not None:
        # Native Workflow calls accept only a path, with no digest to check at launch.
        return fire_workflow(path, cwd=cwd, run_id=run_id, expected=expected)

    submitter = ""
    if run_id:
        from coordinator_core.ops.dispatch_emit.failed_fire_halt import submitter_of

        submitter = submitter_of(Path(cwd or os.getcwd()), run_id) or ""
    route = native_route.resolve(submitter)
    if route.kind == native_route.NATIVE and run_id:
        delivery = native_route.handoff_notice(run_id, path, {}, submitter)
        if delivery.status not in ("delivered", "already-delivered", "handed-off", "queued"):
            print(f"emit-dispatch-workflow: native handoff to {submitter} undelivered ({delivery.status}); run the native_call yourself", file=sys.stderr)
        return {
            "native": True,
            "native_call": native_route.native_call(path, {}, run_id),
            "handoff": delivery.status,
            "notify_to": submitter,
        }
    print(f"emit-dispatch-workflow: {route.reason}", file=sys.stderr)
    return fire_workflow(path, cwd=cwd, run_id=run_id)


def _normalized_expected_sha(value: "Optional[str]") -> "Optional[str]":
    return value.strip().lower() if value is not None else None


def _fire_script_main(args: argparse.Namespace) -> int:
    """Fire an existing script with a caller-supplied digest."""
    import hashlib

    from coordinator_core.ops.dispatch_emit.op import FiredDriftError
    from coordinator_core.ops.workflow_fire.fire import ScriptNotFoundError

    expected = _normalized_expected_sha(args.expect_script_sha256)
    if not expected:
        print("emit-dispatch-workflow: ERROR — --fire-script requires --expect-script-sha256", file=sys.stderr)
        return EXIT_USAGE
    script = Path(args.fire_script)
    if not script.is_file():
        print(f"emit-dispatch-workflow: ERROR — --fire-script {args.fire_script!r} is not a file; not fired", file=sys.stderr)
        return EXIT_DATA_ERROR
    try:
        actual = hashlib.sha256(script.read_bytes()).hexdigest()
    except OSError as exc:
        print(f"emit-dispatch-workflow: ERROR — --fire-script {args.fire_script!r} unreadable: {exc}", file=sys.stderr)
        return EXIT_DATA_ERROR
    if actual != expected:
        print(
            f"emit-dispatch-workflow: ERROR — --expect-script-sha256 {expected} does not match "
            f"the script's sha256 {actual}; not fired",
            file=sys.stderr,
        )
        return EXIT_DATA_ERROR
    repo_root = Path(args.repo_root).resolve() if args.repo_root else None
    try:
        fire_record = _fire_or_hand_off(
            str(script), cwd=str(repo_root) if repo_root else None, run_id=None, expected=expected,
        )
    except (FiredDriftError, ScriptNotFoundError, OSError) as exc:
        print(f"emit-dispatch-workflow: ERROR — {exc}", file=sys.stderr)
        return EXIT_DATA_ERROR
    print(json.dumps({"path": str(script), "sha256": actual, "fire": fire_record}, indent=2, sort_keys=True))
    return EXIT_OK


def _report_close_route_emit(result: dict, args: argparse.Namespace) -> int:
    """Print a --rejudge/--reverify-delivery emission; under --fire, fire it and print the
    handle. Trap: a close route that drops --fire returns no handle, and a headless caller
    reads that silence as a fire."""
    if not args.fire:
        print(json.dumps(result, indent=2, sort_keys=True))
        print(f"\n  Workflow({{ scriptPath: {json.dumps(result['path'])} }})", file=sys.stderr)
        return EXIT_OK
    from coordinator_core.ops.dispatch_emit.op import FiredDriftError
    from coordinator_core.ops.workflow_fire.fire import ScriptNotFoundError

    expected = _normalized_expected_sha(args.expect_script_sha256)
    try:
        fire_record = _fire_or_hand_off(
            result["path"], cwd=args.repo_root or None, run_id=result.get("run_id"), expected=expected,
        )
    except (FiredDriftError, ScriptNotFoundError) as exc:
        print(json.dumps(result, indent=2, sort_keys=True))
        if expected is None:
            raise
        print(f"emit-dispatch-workflow: ERROR — {exc}", file=sys.stderr)
        return EXIT_DATA_ERROR
    except Exception:
        print(json.dumps(result, indent=2, sort_keys=True))
        raise
    print(json.dumps({**result, "fire": fire_record}, indent=2, sort_keys=True))
    return EXIT_OK


def main(argv: "Optional[list[str]]" = None) -> int:
    """CLI entry. `--repo DIR` runs the whole invocation as if from DIR (cwd restored on return)."""
    argv = list(argv if argv is not None else sys.argv[1:])
    pre = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    pre.add_argument("--repo", dest="repo_dir", default=None)
    repo_dir = pre.parse_known_args(argv)[0].repo_dir
    if repo_dir is None:
        return _main(argv)
    target = Path(repo_dir).expanduser()
    if not target.is_dir():
        print(f"emit-dispatch-workflow: ERROR — --repo {repo_dir!r} is not a directory", file=sys.stderr)
        return EXIT_USAGE
    target = target.resolve()
    if not any(a == "--repo-root" or a.startswith("--repo-root=") for a in argv):
        argv += ["--repo-root", str(target)]
    prior = os.getcwd()
    os.chdir(target)
    try:
        return _main(argv)
    finally:
        os.chdir(prior)


def _main(argv: "list[str]") -> int:
    if argv[:1] == ["--retest-targeted"]:
        from coordinator_core.ops.dispatch_emit import retest_targeted

        return retest_targeted.main(argv[1:])
    if argv[:1] == ["--select-tests"]:
        from coordinator_core.ops.dispatch_emit import diff_test_select

        return diff_test_select.main(argv[1:])
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.pin_blob and (
        args.merge_digests or args.fire_script is not None or args.mark_landed_phase
        or args.rejudge or args.reverify_delivery is not None or args.restamp or args.resume_from
    ):
        print(
            "emit-dispatch-workflow: ERROR — --pin-blob requires a dispatch emit route",
            file=sys.stderr,
        )
        return EXIT_USAGE

    if args.merge_digests:
        return _merge_digests_main(args.merge_digests)

    if args.fire_script is not None:
        return _fire_script_main(args)
    if args.expect_script_sha256 is not None and not args.fire:
        print(
            "emit-dispatch-workflow: ERROR — --expect-script-sha256 needs --fire or --fire-script",
            file=sys.stderr,
        )
        return EXIT_USAGE

    review_only_error = _review_only_refusal(args)
    if review_only_error:
        print(f"emit-dispatch-workflow: ERROR — {review_only_error}", file=sys.stderr)
        return EXIT_USAGE

    if args.mark_landed_phase:
        if args.plan or args.inventory or args.out_path or args.fire or args.restamp:
            print(
                "emit-dispatch-workflow: ERROR — --mark-landed is exclusive of "
                "--plan/--inventory/--out/--fire/--restamp",
                file=sys.stderr,
            )
            return EXIT_USAGE
        return _do_mark_landed(args.script_positional, args.mark_landed_phase, args.sha)

    if args.as_agent_brief:
        if not args.rejudge or not args.plan or args.out_path or args.fire:
            print(
                "emit-dispatch-workflow: ERROR — --as-agent-brief needs --rejudge and --plan, "
                "and excludes --out/--fire",
                file=sys.stderr,
            )
            return EXIT_USAGE
        from coordinator_core.ops.dispatch_emit.op import _installed_plugin_root
        from coordinator_core.ops.dispatch_emit.emit import resolve_agent_type_host
        from coordinator_core.ops.dispatch_emit.reverify_delivery import ReverifyRefused, emit_rejudge_brief

        try:
            brief = emit_rejudge_brief(
                repo_root=Path(args.repo_root).resolve() if args.repo_root else Path.cwd(),
                plan_path=args.plan,
                review_record=args.review_record,
                agent_type_host=resolve_agent_type_host(
                    coordinator_agent_type_host=os.environ.get("COORDINATOR_AGENT_TYPE_HOST"),
                    claude_plugin_root=os.environ.get("CLAUDE_PLUGIN_ROOT") or _installed_plugin_root(),
                ),
            )
        except (ReverifyRefused, *_DATA_ERRORS) as exc:
            print(f"emit-dispatch-workflow: ERROR — {exc}", file=sys.stderr)
            return EXIT_DATA_ERROR
        print(json.dumps(brief, indent=2, sort_keys=True))
        return EXIT_OK

    if args.rejudge:
        if args.plan and not args.out_path:
            args.out_path = str(Path(args.plan).parent / f"{Path(args.plan).stem}{_REQUIRED_OUT_SUFFIX}")
        if not args.plan or not args.out_path or not args.out_path.endswith(_REQUIRED_OUT_SUFFIX):
            print(
                f"emit-dispatch-workflow: ERROR — --rejudge needs --plan; --out defaults to "
                f"<plan>{_REQUIRED_OUT_SUFFIX} beside the plan and must end {_REQUIRED_OUT_SUFFIX!r}",
                file=sys.stderr,
            )
            return EXIT_USAGE
        from coordinator_core.ops.dispatch_emit.op import _installed_plugin_root
        from coordinator_core.ops.dispatch_emit.emit import resolve_agent_type_host
        from coordinator_core.ops.dispatch_emit.reverify_delivery import ReverifyRefused, emit_rejudge

        try:
            result = emit_rejudge(
                repo_root=Path(args.repo_root).resolve() if args.repo_root else Path.cwd(),
                plan_path=args.plan,
                review_record=args.review_record,
                out_path=args.out_path,
                agent_type_host=resolve_agent_type_host(
                    coordinator_agent_type_host=os.environ.get("COORDINATOR_AGENT_TYPE_HOST"),
                    claude_plugin_root=os.environ.get("CLAUDE_PLUGIN_ROOT") or _installed_plugin_root(),
                ),
            )
        except (ReverifyRefused, *_DATA_ERRORS) as exc:
            print(f"emit-dispatch-workflow: ERROR — {exc}", file=sys.stderr)
            return EXIT_DATA_ERROR
        return _report_close_route_emit(result, args)

    if args.reverify_delivery is not None:
        if args.plan and not args.out_path:
            args.out_path = str(Path(args.plan).parent / f"{Path(args.plan).stem}{_REQUIRED_OUT_SUFFIX}")
        if not args.plan or not args.out_path or not args.out_path.endswith(_REQUIRED_OUT_SUFFIX):
            print(
                f"emit-dispatch-workflow: ERROR — --reverify-delivery needs --plan; --out defaults to "
                f"<plan>{_REQUIRED_OUT_SUFFIX} beside the plan and must end {_REQUIRED_OUT_SUFFIX!r}",
                file=sys.stderr,
            )
            return EXIT_USAGE
        from coordinator_core.ops.dispatch_emit.op import _installed_plugin_root
        from coordinator_core.ops.dispatch_emit.emit import resolve_agent_type_host
        from coordinator_core.ops.dispatch_emit.reverify_delivery import ReverifyRefused, emit_reverify

        try:
            result = emit_reverify(
                repo_root=Path(args.repo_root).resolve() if args.repo_root else Path.cwd(),
                plan_path=args.plan,
                run_record=args.reverify_delivery,
                out_path=args.out_path,
                agent_type_host=resolve_agent_type_host(
                    coordinator_agent_type_host=os.environ.get("COORDINATOR_AGENT_TYPE_HOST"),
                    claude_plugin_root=os.environ.get("CLAUDE_PLUGIN_ROOT") or _installed_plugin_root(),
                ),
            )
        except (ReverifyRefused, *_DATA_ERRORS) as exc:
            print(f"emit-dispatch-workflow: ERROR — {exc}", file=sys.stderr)
            return EXIT_DATA_ERROR
        return _report_close_route_emit(result, args)

    if args.restamp:
        if args.plan or args.inventory or args.out_path or args.fire:
            print(
                "emit-dispatch-workflow: ERROR — --restamp is exclusive of "
                "--plan/--inventory/--out/--fire",
                file=sys.stderr,
            )
            return EXIT_USAGE
        return _do_restamp(args.restamp)

    if args.resume_from:
        if args.plan or args.inventory or args.queue or args.profile or args.ask is not None or args.sizing or args.fire:
            print(
                "emit-dispatch-workflow: ERROR — --resume-from is exclusive of "
                "--plan/--inventory/--queue/--profile/--ask/--sizing/--fire",
                file=sys.stderr,
            )
            return EXIT_USAGE
        if not args.out_path or not Path(args.out_path).name.endswith(_REQUIRED_OUT_SUFFIX):
            print(
                f"emit-dispatch-workflow: ERROR — --resume-from needs --out ending {_REQUIRED_OUT_SUFFIX!r}",
                file=sys.stderr,
            )
            return EXIT_USAGE
        return _do_resume(args)

    is_pipeline_route = args.pipeline is not None
    if args.research and not isinstance(args.ask, str):
        print("emit-dispatch-workflow: ERROR — --research needs --ask PROMPT", file=sys.stderr)
        return EXIT_USAGE
    multi_ask_error = _research_multi_ask_refusal(args)
    if multi_ask_error:
        print(f"emit-dispatch-workflow: ERROR — {multi_ask_error}", file=sys.stderr)
        return EXIT_USAGE
    is_research_route = bool(args.from_sizing) or args.research
    if is_research_route:
        others = [
            flag
            for flag, value in (
                ("--plan", args.plan),
                ("--inventory", args.inventory),
                ("--queue", args.queue),
                ("--profile", args.profile),
                ("--sizing", args.sizing),
                ("--pipeline", is_pipeline_route),
                ("--writes", args.writes),
                ("--baton", args.baton),
                ("--deliverable-id", args.deliverable_id),
                ("--fire", args.fire),
                ("--ask", args.from_sizing and args.ask is not None),
                ("--research", args.from_sizing and args.research),
            )
            if value
        ]
        if others:
            print(
                f"emit-dispatch-workflow: ERROR — the research route is exclusive of {', '.join(others)}",
                file=sys.stderr,
            )
            return EXIT_USAGE
    per_group = bool(args.per_group or args.group_refs)
    if per_group and (not args.from_sizing or args.out_path):
        problem = "--per-group/--group needs --from-sizing" if not args.from_sizing else (
            "--per-group/--group derives each group's script path and is exclusive of --out"
        )
        print(f"emit-dispatch-workflow: ERROR — {problem}", file=sys.stderr)
        return EXIT_USAGE
    ask_route_early = (args.ask is not None or bool(args.sizing)) and not is_research_route
    if args.context and not is_research_route and not ask_route_early:
        print("emit-dispatch-workflow: ERROR — --context requires --from-sizing or --research", file=sys.stderr)
        return EXIT_USAGE
    if args.brief_file and not ask_route_early:
        print("emit-dispatch-workflow: ERROR — --brief-file requires --ask or --sizing", file=sys.stderr)
        return EXIT_USAGE
    if args.brief and args.brief_file:
        print("emit-dispatch-workflow: ERROR — --brief and --brief-file are mutually exclusive", file=sys.stderr)
        return EXIT_USAGE
    precheck_context_checks: list[dict] = []
    sizing_context: tuple[str, ...] = ()
    if ask_route_early and args.sizing and not args.context:
        sizing_context = _recorded_sizing_context(args.sizing, args.repo_root)
    params: dict = {"force": args.force}
    if ask_route_early and (args.brief_file or args.context or sizing_context):
        # Argv decides this refusal, so it lands before the load-admission hold below.
        from coordinator_core.ops.dispatch_emit.ask_brief import EmBriefRefused

        early_root = Path(args.repo_root).resolve() if args.repo_root else _default_repo_root_from_cwd()
        try:
            precheck_context_checks = _context_precheck(
                early_root or Path.cwd(), params, brief_file=args.brief_file,
                context=args.context or sizing_context,
            )
        except EmBriefRefused as exc:
            print(f"emit-dispatch-workflow: ERROR — {exc}", file=sys.stderr)
            return EXIT_DATA_ERROR
    if args.slug is not None:
        from coordinator_core.ops.dispatch_emit.research_emit import given_slug_refusal

        if not is_research_route:
            print("emit-dispatch-workflow: ERROR — --slug requires --from-sizing or --research", file=sys.stderr)
            return EXIT_USAGE
        slug_refusal = given_slug_refusal(args.slug)
        if slug_refusal:
            print(f"emit-dispatch-workflow: ERROR — --slug {args.slug!r}: {slug_refusal}", file=sys.stderr)
            return EXIT_USAGE
    if args.local_only and not is_research_route:
        print("emit-dispatch-workflow: ERROR — --local-only requires --from-sizing or --research", file=sys.stderr)
        return EXIT_USAGE
    for flag, given in (("--permanence", args.permanence), ("--audience", args.audience)):
        if given is not None and not is_research_route:
            print(f"emit-dispatch-workflow: ERROR — {flag} requires --from-sizing or --research", file=sys.stderr)
            return EXIT_USAGE
    pipeline_only = [
        flag
        for flag, value in (
            ("--brief", args.brief if not ask_route_early else None),
            ("--subjects", args.subjects),
            ("--scratch-dir", args.scratch_dir if not is_research_route else None),
            ("--resume-missing", args.resume_missing),
            ("--labels", args.labels),
            ("--flag", args.flag if not is_research_route else None),
            ("--list", args.list if not is_research_route else None),
            ("--validator", args.validator),
        )
        if value
    ]
    if pipeline_only and not is_pipeline_route:
        print(
            f"emit-dispatch-workflow: ERROR — {', '.join(pipeline_only)} require --pipeline",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if is_pipeline_route:
        others = [
            flag
            for flag, value in (
                ("--plan", args.plan),
                ("--inventory", args.inventory),
                ("--queue", args.queue),
                ("--profile", args.profile),
                ("--ask", args.ask is not None),
                ("--sizing", args.sizing),
                ("--writes", args.writes),
                ("--fire", args.fire),
            )
            if value
        ]
        if others:
            print(
                f"emit-dispatch-workflow: ERROR — --pipeline is exclusive of {', '.join(others)}",
                file=sys.stderr,
            )
            return EXIT_USAGE
        if not args.brief:
            print(
                "emit-dispatch-workflow: ERROR — --pipeline needs --brief PATH",
                file=sys.stderr,
            )
            return EXIT_USAGE

    is_queue_route = bool(args.queue) or bool(args.profile)

    is_ask_route = (args.ask is not None or bool(args.sizing)) and not is_research_route

    if args.stop_after and not is_ask_route:
        print(
            "emit-dispatch-workflow: ERROR — --stop-after is accepted only with --ask/--sizing",
            file=sys.stderr,
        )
        return EXIT_USAGE

    if args.ask_source and not is_ask_route:
        print(
            "emit-dispatch-workflow: ERROR — --ask-source is accepted only with --ask/--sizing",
            file=sys.stderr,
        )
        return EXIT_USAGE

    if args.writes and not is_ask_route:
        print(
            "emit-dispatch-workflow: ERROR — --writes is accepted only with --ask/--sizing",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if args.all_of_pm_ask and not is_ask_route:
        print(
            "emit-dispatch-workflow: ERROR — --all-of-pm-ask is accepted only with --ask/--sizing",
            file=sys.stderr,
        )
        return EXIT_USAGE

    if (args.baton or args.deliverable_id) and not is_ask_route:
        print(
            "emit-dispatch-workflow: ERROR — --baton/--deliverable-id are accepted only with "
            "--ask/--sizing",
            file=sys.stderr,
        )
        return EXIT_USAGE

    if is_ask_route and args.fire:
        print(
            "emit-dispatch-workflow: ERROR — --fire is not accepted with --ask/--sizing; "
            "fire the printed Workflow({...}) line in-session.",
            file=sys.stderr,
        )
        return EXIT_USAGE

    if is_ask_route and (is_queue_route or args.plan or args.inventory):
        print(
            "emit-dispatch-workflow: ERROR — --ask/--sizing is exclusive of "
            "--plan/--inventory/--queue/--profile",
            file=sys.stderr,
        )
        return EXIT_USAGE

    if args.ask is True and not args.sizing:
        print(
            "emit-dispatch-workflow: ERROR — --ask needs a PROMPT or --sizing",
            file=sys.stderr,
        )
        return EXIT_USAGE

    if isinstance(args.ask, str) and args.sizing:
        print(
            "emit-dispatch-workflow: ERROR — --ask PROMPT is exclusive of --sizing",
            file=sys.stderr,
        )
        return EXIT_USAGE

    if is_queue_route and (args.plan or args.inventory):
        print(
            "emit-dispatch-workflow: ERROR — --queue/--profile is exclusive of "
            "--plan/--inventory",
            file=sys.stderr,
        )
        return EXIT_USAGE

    if (
        not is_queue_route and not args.plan and not args.inventory and not is_ask_route
        and not is_pipeline_route and not is_research_route
    ):
        print(
            "emit-dispatch-workflow: ERROR — one of --plan, --inventory, --ask, --sizing, "
            "--pipeline, --from-sizing, or --restamp is required",
            file=sys.stderr,
        )
        return EXIT_USAGE

    lane_flags = [
        flag
        for flag, value in (
            ("--lanes", args.lanes),
            ("--part", args.part),
            ("--lane-count", args.lane_count),
            ("--hot-files", args.hot_files),
        )
        if value is not None and value is not False
    ]
    if lane_flags:
        problem = None
        if not args.inventory:
            problem = f"{', '.join(lane_flags)} requires --inventory"
        elif args.part and not args.lanes:
            problem = "--part requires --lanes"
        elif (args.lane_count or args.hot_files) and not args.lanes:
            problem = "--lane-count/--hot-files require --lanes"
        elif args.out_path or args.fire:
            problem = "--lanes derives each part's script path and is exclusive of --out/--fire"
        if problem:
            print(f"emit-dispatch-workflow: ERROR — {problem}", file=sys.stderr)
            return EXIT_USAGE

    if args.where and args.where_file:
        print(
            "emit-dispatch-workflow: ERROR — --where is exclusive of --where-file",
            file=sys.stderr,
        )
        return EXIT_USAGE

    if (args.hold or args.hold_reason) and (not args.plan or args.inventory or args.review_only is not None):
        print(
            "emit-dispatch-workflow: ERROR — --hold/--hold-reason apply to --plan alone "
            "(not --inventory or --review-only)",
            file=sys.stderr,
        )
        return EXIT_USAGE

    if (args.where or args.where_file) and not is_queue_route:
        print(
            "emit-dispatch-workflow: ERROR — --where/--where-file requires "
            "--queue/--profile (the queue route)",
            file=sys.stderr,
        )
        return EXIT_USAGE

    if is_queue_route and (not args.queue or not args.profile):
        print(
            "emit-dispatch-workflow: ERROR — the queue route requires --queue and --profile",
            file=sys.stderr,
        )
        return EXIT_USAGE

    if not is_queue_route:
        # Restated from coordinator-content-repo emit-dispatch-workflow.py (review(slice A),
        # 08fb23d21): these flags are queue-route-only and are otherwise
        # silently ignored by the --plan/--inventory/--restamp route -- a
        # caller who drops --queue/--profile while editing a queue invocation
        # gets a normal emit with no signal that these did nothing.
        queue_only_set = [
            flag
            for flag, value in (
                ("--profile", args.profile),
                ("--appetite", args.appetite if args.appetite != "standard" else None),
                ("--profile-dir", args.profile_dir),
                ("--where", args.where),
                ("--where-file", args.where_file),
                ("--limit", args.limit),
                ("--budget-tokens", args.budget_tokens),
                ("--stage-model", args.stage_model),
            )
            if value
        ]
        if queue_only_set:
            print(
                f"emit-dispatch-workflow: ERROR — {', '.join(queue_only_set)} "
                f"{'is' if len(queue_only_set) == 1 else 'are'} queue-route-only and "
                "require --queue and --profile -- without them, the plan/inventory/"
                "restamp route runs and silently ignores them.",
                file=sys.stderr,
            )
            return EXIT_USAGE

    if is_queue_route and not args.profile_dir:
        try:
            args.profile_dir = _default_profile_dir(args.profile)
        except _ProfileDirUnresolved as exc:
            print(f"emit-dispatch-workflow: ERROR — {exc}", file=sys.stderr)
            return EXIT_USAGE

    if not args.out_path and args.plan and not is_queue_route:
        # Default --out to <plan-basename>.workflow.mjs beside the plan, the
        # plan route's only unambiguous target. The --inventory route defaults
        # in the op (beside its minted spine); the queue route has no single
        # plan file to derive a basename from and keeps requiring --out.
        args.out_path = str(Path(args.plan).parent / f"{Path(args.plan).stem}{_REQUIRED_OUT_SUFFIX}")

    if (
        not args.out_path
        and not is_ask_route
        and not is_pipeline_route
        and not is_research_route
        and not args.lanes
        and not (args.inventory and not is_queue_route)
    ):
        print("emit-dispatch-workflow: ERROR — --out is required", file=sys.stderr)
        return EXIT_USAGE

    out_path = Path(args.out_path) if args.out_path else None
    if out_path is not None and not out_path.name.endswith(_REQUIRED_OUT_SUFFIX):
        print(
            f"emit-dispatch-workflow: ERROR — --out {args.out_path!r} does not end "
            f"{_REQUIRED_OUT_SUFFIX!r}. Accepted shape: <name>{_REQUIRED_OUT_SUFFIX} "
            f"(e.g. --out {out_path.with_name('run' + _REQUIRED_OUT_SUFFIX)}).",
            file=sys.stderr,
        )
        return EXIT_USAGE

    preamble_text: "Optional[str]" = None
    preamble_sha256: "Optional[str]" = None
    if args.preamble_path:
        import hashlib

        try:
            preamble_bytes = Path(args.preamble_path).read_bytes()
        except OSError as exc:
            print(
                f"emit-dispatch-workflow: ERROR — --preamble {args.preamble_path!r} "
                f"unreadable: {exc}",
                file=sys.stderr,
            )
            return EXIT_USAGE
        preamble_text = preamble_bytes.decode("utf-8")
        preamble_sha256 = hashlib.sha256(preamble_bytes).hexdigest()

    box_terms: "list[str]" = []
    if not args.box_terms_path:
        # The box's standing terms bind every brief emitted here, not only the ones whose
        # driver remembered the flag.
        from coordinator_core.machine_resolver import registry_get

        args.box_terms_path = registry_get(BOX_TERMS_KEY)
    if args.box_terms_path:
        try:
            raw_terms = Path(args.box_terms_path).read_text(encoding="utf-8")
        except OSError as exc:
            print(
                f"emit-dispatch-workflow: ERROR — --box-terms {args.box_terms_path!r} "
                f"unreadable: {exc}",
                file=sys.stderr,
            )
            return EXIT_USAGE
        box_terms = [ln.strip() for ln in raw_terms.splitlines() if ln.strip()]
        if not box_terms:
            print(
                f"emit-dispatch-workflow: ERROR — --box-terms {args.box_terms_path!r} names no term",
                file=sys.stderr,
            )
            return EXIT_USAGE
        terms_block = "Box terms (from the driver; binding):" + "".join(f"\n- {t}" for t in box_terms)
        preamble_text = f"{preamble_text}\n\n{terms_block}" if preamble_text else terms_block

    repo_root = Path(args.repo_root).resolve() if args.repo_root else None
    if repo_root is None and is_queue_route:
        repo_root = _default_repo_root_from_cwd()

    # Venue is read here, in the dispatching session's own env: the op body may
    # run warm-served, where os.environ belongs to whoever spawned the server.
    from coordinator_core.ops.dispatch_emit.cross_repo_write_refusal import is_remote_venue

    if args.cross_repo_approved or is_remote_venue():
        params["cross_repo_approved"] = True
    if args.out_path:
        params["output_path"] = args.out_path
    if args.fanout:
        params["fanout_group"] = args.fanout
    if args.pin_blob:
        params["blob_pins"] = list(args.pin_blob)
    if args.exact_tests:
        params["exact_tests"] = list(args.exact_tests)
    if is_ask_route:
        params["ask"] = args.ask if args.ask is not None else True
        if args.sizing:
            params["sizing_path"] = args.sizing
        if args.stop_after:
            params["stop_after"] = args.stop_after
        if args.ask_source:
            params["ask_source"] = args.ask_source
        if args.writes:
            params["writes"] = list(args.writes)
        if args.baton:
            params["baton"] = args.baton
        if args.deliverable_id:
            params["deliverable_id"] = args.deliverable_id
        if args.brief:
            params["ask_brief"] = args.brief
        if args.brief_file:
            params["ask_brief_file"] = args.brief_file
        if args.context:
            params["ask_context"] = [*args.context]
        if precheck_context_checks:
            params["ask_context_precheck"] = precheck_context_checks
        if args.all_of_pm_ask:
            params["all_of_pm_ask"] = True
        if args.chatty:
            params["chatty"] = True
        if repo_root is None:
            repo_root = _default_repo_root_from_cwd()
    if is_research_route:
        if args.from_sizing:
            params["from_sizing"] = args.from_sizing
            if per_group:
                from coordinator_core.ops.dispatch_emit import research_groups as rg

                params[rg.PER_GROUP_PARAM] = True
                if args.group_refs:
                    params[rg.GROUPS_PARAM] = list(args.group_refs)
        else:
            params["research"] = True
            params["ask"] = args.ask
            from coordinator_core.ops import _research_contract as rc

            if args.ask_repeats or args.targets:
                params[rc.SCOUT_QUESTIONS_PARAM] = _scout_questions(args)
            if args.scout_mode:
                params[rc.SCOUT_MODE_PARAM] = args.scout_mode
        try:
            if args.list:
                params["lists"] = _parse_lists(args.list)
            if args.flag:
                params["flags"] = _parse_flags(args.flag)
        except PipelineEmitRefused as exc:
            for reason in exc.reasons:
                print(f"emit-dispatch-workflow: ERROR — {reason}", file=sys.stderr)
            return EXIT_DATA_ERROR
        if args.scratch_dir:
            params["scratch_dir"] = args.scratch_dir
        if args.local_only:
            params["local_only"] = True
        if args.permanence is not None:
            params["permanence"] = args.permanence
        if args.audience is not None:
            params["audience"] = args.audience
        if args.slug:
            params["topic_slug"] = args.slug
        if args.context:
            params["context"] = args.context
        if repo_root is None:
            repo_root = _default_repo_root_from_cwd()
    if is_pipeline_route:
        params["pipeline"] = args.pipeline
        params["brief"] = args.brief
        try:
            if args.subjects:
                params["subjects"] = _load_subjects(args.subjects)
            if args.flag:
                params["flags"] = _parse_flags(args.flag)
            if args.list:
                params["lists"] = _parse_lists(args.list)
        except PipelineEmitRefused as exc:
            for reason in exc.reasons:
                print(f"emit-dispatch-workflow: ERROR — {reason}", file=sys.stderr)
            return EXIT_DATA_ERROR
        if args.scratch_dir:
            params["scratch_dir"] = args.scratch_dir
        if args.validator is not None:
            params["validator"] = args.validator
        if args.resume_missing:
            if not args.scratch_dir:
                print(
                    "emit-dispatch-workflow: ERROR — --resume-missing requires --scratch-dir "
                    "(the interrupted run's scratch dir)",
                    file=sys.stderr,
                )
                return EXIT_USAGE
            params["resume_missing"] = True
        if args.labels:
            params["labels"] = list(args.labels)
        if repo_root is None:
            repo_root = _default_repo_root_from_cwd()
    if args.plan:
        params["plan_path"] = args.plan
        if args.chatty:
            params["chatty"] = True
        hold_ids = [r.strip() for r in (args.hold or "").split(",") if r.strip()]
        if hold_ids:
            if not (args.hold_reason or "").strip():
                print("emit-dispatch-workflow: ERROR — --hold requires --hold-reason", file=sys.stderr)
                return EXIT_USAGE
            params["hold_rows"] = hold_ids
            params["hold_reason"] = args.hold_reason.strip()
        elif args.hold_reason:
            print("emit-dispatch-workflow: ERROR — --hold-reason requires --hold", file=sys.stderr)
            return EXIT_USAGE
        if args.only_incomplete:
            from coordinator_core.ops.dispatch_emit.emit import landed_rows_from_text

            try:
                run_text = Path(args.only_incomplete).read_text(encoding="utf-8")
            except OSError as exc:
                print(
                    f"emit-dispatch-workflow: ERROR — --only-incomplete takes a file path "
                    f"(git log dump or run output); {args.only_incomplete!r} unreadable: {exc}",
                    file=sys.stderr,
                )
                return EXIT_USAGE
            landed_from_run = set(landed_rows_from_text(run_text))
            if args.plan and not args.inventory:
                landed_from_run |= _spine_rows_done_per_task_output(args.plan, args.only_incomplete)
            owed_tests = _pytest_owed_rows_of(args.only_incomplete)
            if owed_tests:
                params["owed_test_rows"] = sorted(owed_tests)
                landed_from_run |= owed_tests
            params["landed_rows"] = sorted(landed_from_run)
        if args.only is not None:
            refusal = _only_subset_holds(args, params, repo_root)
            if refusal:
                print(f"emit-dispatch-workflow: ERROR — {refusal}", file=sys.stderr)
                return EXIT_USAGE
    if args.review_only is not None:
        from coordinator_core.ops.dispatch_emit.emit import landed_rows_from_text
        from coordinator_core.ops.dispatch_emit.spine_read import SpineReadError, coded_row_ids

        review_set = {r.strip() for chunk in (args.rows or ()) for r in chunk.split(",") if r.strip()}
        if args.review_only:
            try:
                text = Path(args.review_only).read_text(encoding="utf-8")
            except OSError as exc:
                print(
                    f"emit-dispatch-workflow: ERROR — --review-only {args.review_only!r} "
                    f"unreadable: {exc}",
                    file=sys.stderr,
                )
                return EXIT_USAGE
            review_set |= landed_rows_from_text(text, exclude_stop_rule=False)
        if not review_set and args.inventory:
            print(
                "emit-dispatch-workflow: ERROR — --review-only with --inventory names no row: "
                "pass --rows or RUN_TEXT with checkpoint subjects",
                file=sys.stderr,
            )
            return EXIT_USAGE
        if not review_set:
            try:
                review_set = set(coded_row_ids(args.plan))
            except (OSError, SpineReadError) as exc:
                print(f"emit-dispatch-workflow: ERROR — {exc}", file=sys.stderr)
                return EXIT_DATA_ERROR
        review_rows = sorted(review_set)
        if not review_rows:
            print(
                "emit-dispatch-workflow: ERROR — --review-only names no row: pass --rows, "
                "RUN_TEXT with checkpoint subjects, or a plan with coded rows",
                file=sys.stderr,
            )
            return EXIT_DATA_ERROR
        params["review_only_rows"] = review_rows
        params["run_base_sha"] = args.run_base
    if args.inventory:
        params["inventory_path"] = args.inventory
        if args.max_rows is not None:
            params["max_rows"] = args.max_rows
        if args.row_budget is not None:
            params["row_budget"] = args.row_budget
        if args.lanes:
            params["lanes"] = True
            for name in ("part", "lane_count", "hot_files"):
                if getattr(args, name) is not None:
                    params[name] = getattr(args, name)
        inventory_root = repo_root or _default_repo_root_from_cwd()
        if inventory_root is not None:
            params["inventory_repo_root"] = str(inventory_root)
    if box_terms:
        params["box_terms"] = box_terms
        params["box_terms_path"] = args.box_terms_path
    if preamble_text is not None:
        params["preamble"] = preamble_text
        params["preamble_path"] = args.preamble_path
        params["preamble_sha256"] = preamble_sha256

    if is_queue_route:
        params["queue"] = args.queue
        params["profile"] = args.profile
        params["profile_dir"] = args.profile_dir
        params["appetite"] = args.appetite

        where = None
        try:
            if args.where:
                where = json.loads(args.where)
            elif args.where_file:
                where = json.loads(Path(args.where_file).read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            print(
                f"emit-dispatch-workflow: ERROR — --where/--where-file is not "
                f"valid JSON: {exc}",
                file=sys.stderr,
            )
            return EXIT_USAGE

        stage_models: dict = {}
        for item in args.stage_model or ():
            kind, sep, model = item.partition("=")
            if not sep or not kind.strip() or not model.strip():
                print(
                    f"emit-dispatch-workflow: ERROR — --stage-model {item!r} is not KIND=MODEL",
                    file=sys.stderr,
                )
                return EXIT_USAGE
            stage_models[kind.strip()] = model.strip()
        if stage_models:
            params["stage_models"] = stage_models

        overrides: dict = {}
        if where is not None:
            overrides["where"] = where
        if args.limit is not None:
            overrides["limit"] = args.limit
        if args.budget_tokens is not None:
            overrides["budget_tokens"] = args.budget_tokens
        if overrides:
            params["overrides"] = overrides

    # Lazy imports (not module-level) so a test can stub `admission` via
    # `monkeypatch.setitem(sys.modules, "coordinator_core.ops.dispatch_emit.admission", fake)`
    # before this function runs -- a top-level `from ... import admission` would bind the
    # real module at cli.py's own import time, before any test gets a chance to swap it.
    from coordinator_core.ops.dispatch_emit import admission
    from coordinator_core.telemetry import op_latency

    hold_allowed = op_latency.execution_route() != op_latency.WARM_SERVER
    admission_record = admission.await_admission(Path.cwd(), hold_allowed=hold_allowed)
    notice = notice_line(admission_record)
    if notice:
        print(notice, file=sys.stderr)

    regenerable_dirty = None
    if args.pin_blob:
        # Ahead of the dirty-write-set guard: a pin names the very drafts that guard would
        # refuse first, and the pin refusal is the one that names the tree SHA.
        from coordinator_core.ops.dispatch_emit.blob_pins import (
            BlobPinMismatchError,
            check_blob_pins,
            parse_blob_pins,
        )
        from coordinator_core.ops.dispatch_emit.op import _repo_root_for_plan

        pin_root = repo_root or (_repo_root_for_plan(args.plan) if args.plan else None) or Path.cwd()
        try:
            check_blob_pins(pin_root, parse_blob_pins(list(args.pin_blob)))
        except BlobPinMismatchError as exc:
            print(f"emit-dispatch-workflow: ERROR — BlobPinMismatchError: {exc}", file=sys.stderr)
            return EXIT_DATA_ERROR
        if repo_root is None:
            params["repo_root"] = str(pin_root)
    try:
        if args.plan and not args.inventory:
            from coordinator_core.ops.dispatch_emit.dirty_write_set import (
                guard_against_dirty_write_set,
            )
            from coordinator_core.ops.dispatch_emit.op import _repo_root_for_plan

            guard_root = repo_root or _repo_root_for_plan(args.plan)
            if guard_root is not None:
                hold_set = frozenset(params.get("hold_rows") or ())
                landed_set = frozenset(params.get("landed_rows") or ())
                own_rows: frozenset = frozenset()
                done_rows: frozenset = frozenset()
                if args.only_incomplete:
                    from coordinator_core.ops.dispatch_emit.spine_read import read_spine
                    from coordinator_core.ops.dispatch_emit.wave_map import transitive_dependents

                    spine = read_spine(Path(args.plan))
                    held = set(hold_set)
                    if hold_set:
                        held.update(transitive_dependents(spine, set(hold_set)))
                    landed_set -= _spine_rows_done_per_task_output(args.plan, args.only_incomplete)
                    own_rows = frozenset(r.id for r in spine) - landed_set - held
                    incomplete = _incomplete_chunks_of(args.only_incomplete)
                    if incomplete is not None:
                        done_rows = own_rows - incomplete
                        own_rows &= incomplete
                if args.review_only is not None:
                    own_rows = frozenset(params.get("review_only_rows") or ())
                    if args.review_only:
                        own_rows |= _task_output_row_ids(args.review_only)
                regenerable_dirty = guard_against_dirty_write_set(
                    Path(args.plan), guard_root,
                    hold=hold_set, landed=landed_set, own=own_rows, done=done_rows,
                )
                if regenerable_dirty and "own_leftover" in regenerable_dirty:
                    regenerable_dirty = dict(regenerable_dirty)
                    own_leftover = regenerable_dirty.pop("own_leftover")
                    carried: set = set()
                    for row_id, paths in sorted(own_leftover.items()):
                        if args.review_only is not None:
                            carried.update(paths)
                            print(
                                f"emit-dispatch-workflow: {row_id}: {len(paths)} uncommitted path(s) "
                                "in its own writes carried, withheld from this review-only landing "
                                "(it reviews committed shas only): commit them, then re-emit to "
                                "review them",
                                file=sys.stderr,
                            )
                            continue
                        print(
                            f"emit-dispatch-workflow: {row_id}: {len(paths)} uncommitted path(s) "
                            "in its own writes carried as its prior draft",
                            file=sys.stderr,
                        )
                    if carried:
                        params["review_carried_paths"] = sorted(carried)
                    if "count" not in regenerable_dirty:
                        regenerable_dirty = None
        if params.get("plan_path") and not args.inventory and args.review_only is None:
            params["auto_split"] = True
        try:
            if _whole_set_eligible(params, args):
                try:
                    result = _dispatch_emit({**params, "whole_set_probe": True}, repo_root=repo_root)
                except InventoryTooLargeError:
                    whole_set = _whole_set_part_count(params, args)
                    if whole_set is not None:
                        if args.expect_script_sha256 is not None:
                            print("emit-dispatch-workflow: ERROR — emit inventory parts before firing an individual digest", file=sys.stderr)
                            return EXIT_DATA_ERROR
                        return _emit_inventory_parts(
                            params, repo_root, None, args.fire, admission_record, whole_set
                        )
                    result = _dispatch_emit(params, repo_root=repo_root)
            else:
                result = _dispatch_emit(params, repo_root=repo_root)
        except WidthOverCapError as wide:
            if args.expect_script_sha256 is not None:
                print("emit-dispatch-workflow: ERROR — emit sibling scripts before firing an individual digest", file=sys.stderr)
                return EXIT_DATA_ERROR
            return _emit_sibling_workflows(
                {k: v for k, v in params.items() if k != "auto_split"},
                repo_root, wide, args.sibling, args.fire, admission_record,
            )
        except ScriptOverCapError as over:
            if not args.inventory or args.lanes:
                raise
            if args.expect_script_sha256 is not None:
                print("emit-dispatch-workflow: ERROR — emit inventory parts before firing an individual digest", file=sys.stderr)
                return EXIT_DATA_ERROR
            return _emit_inventory_parts(params, repo_root, over, args.fire, admission_record)
    except SizingHandBack as hand_back:
        print(json.dumps({"hand_back": hand_back.line}, indent=2, sort_keys=True))
        print(hand_back.line, file=sys.stderr)
        return EXIT_OK
    except ScriptOverCapError as exc:
        if args.plan and not args.inventory:
            print(
                f"emit-dispatch-workflow: ERROR — no supported split exists for a direct plan emit: {exc}. "
                "Emit the plan through the inventory route (`--inventory <record>`), which cuts parts.",
                file=sys.stderr,
            )
        else:
            print(f"emit-dispatch-workflow: ERROR — {exc}", file=sys.stderr)
        return EXIT_DATA_ERROR
    except PipelineEmitRefused as exc:
        for reason in exc.reasons:
            print(f"emit-dispatch-workflow: ERROR — {reason}", file=sys.stderr)
        return EXIT_DATA_ERROR
    except _DATA_ERRORS as exc:
        print(f"emit-dispatch-workflow: ERROR — {exc}", file=sys.stderr)
        return EXIT_DATA_ERROR

    if "ok" not in result:
        if result.get("error"):
            print(f"emit-dispatch-workflow: ERROR — {result['error']}", file=sys.stderr)
        else:
            reply_json = json.dumps(result, sort_keys=True, default=str)
            print(f"emit-dispatch-workflow: ERROR — reply carries no `ok`: {reply_json}", file=sys.stderr)
        return EXIT_DATA_ERROR

    if args.inventory and not args.lanes and args.review_only is None and result.get("ok") and result.get("path"):
        minted = last_minted_spine()
        _clear_earlier_outputs(args.inventory, [Path(result["path"])] + ([minted] if minted else []))
    result["admission"] = admission_record
    if regenerable_dirty:
        result["regenerable_dirty"] = regenerable_dirty
    printed = dict(result)
    if isinstance(printed.get("fire_args"), dict):
        printed["fire_args"] = {k: v for k, v in printed["fire_args"].items() if k != "runToken"}
    # stdout is one JSON document: the document is held back until --fire has run
    # and carries the fire record under "fire".
    pending_doc = printed
    split_research = bool(result.get("parts")) and not args.lanes
    group_entries = None
    if per_group:
        from coordinator_core.ops.dispatch_emit import research_groups as rg

        group_entries = result.get(rg.GROUPS_REPLY_KEY)
    if group_entries:
        for entry in group_entries:
            _print_workflow_invocation(entry, is_queue_route=False)
            print(f"emit-dispatch-workflow: {rg.run_line(entry)}", file=sys.stderr)
        print(
            f"emit-dispatch-workflow: {len(group_entries)} groups; each group is its own run; "
            "fire in priority order, independently; each closes on its own next_action.",
            file=sys.stderr,
        )
    elif args.lanes or split_research:
        for emitted in result["parts"]:
            _print_workflow_invocation(
                {**emitted, "fire_args": result.get("fire_args")},
                is_queue_route=False,
            )
        if split_research:
            for emitted in result["parts"]:
                print(
                    f"emit-dispatch-workflow: part {emitted.get('part') or emitted.get('pipeline')}: "
                    f"{emitted.get('path')}",
                    file=sys.stderr,
                )
            print(
                f"emit-dispatch-workflow: the emit was split into {len(result['parts'])} parts; "
                "fire them in order, each after the previous run has landed, "
                "a part that returns segment_halts does not stop the next part. Put the union of "
                "the halted segments (segment_halts[].segment plus the rest of its leg) into "
                "next_action.params.halted_segments, then run next_action.",
                file=sys.stderr,
            )
    else:
        _print_workflow_invocation(
            result, is_queue_route=is_queue_route, profile_dir=args.profile_dir, repo_root=repo_root
        )

    hold = result.get("hold")
    if hold:
        print(
            f"emit-dispatch-workflow: held {', '.join(hold['rows'])} ({hold['reason']}); "
            f"dependents also held: {json.dumps(hold['dependents'], sort_keys=True)}; "
            "re-emit with --only-incomplete once the hold clears",
            file=sys.stderr,
        )

    stall = (result.get("tranche") or {}).get("stall")
    if stall:
        print(
            f"emit-dispatch-workflow: tranche stalled, every row it would emit is held "
            f"({stall_summary(stall)}); the chain stops until the hold clears",
            file=sys.stderr,
        )

    if not split_research and (result.get("inventory_accounting") or result.get("landed_reconciled")):
        _print_accounting(result.get("inventory_accounting"), result.get("landed_reconciled"))

    for plan, rows in (result.get("landed_unevidenced") or {}).items():
        print(
            f"emit-dispatch-workflow: not stamped {plan}: {', '.join(rows)} "
            "(inventory says landed; no landing evidence or an uncleared external gate)",
            file=sys.stderr,
        )

    for key in ("batons", "uncommitted"):
        if key in result:
            print(f"emit-dispatch-workflow: {key}: {json.dumps(result[key])}", file=sys.stderr)
    if (result.get(NOT_ADMITTED_EXTRA_KEY) or {}).get("count", 0) > 0:
        print(
            f"emit-dispatch-workflow: {NOT_ADMITTED_EXTRA_KEY}: "
            f"{json.dumps(result[NOT_ADMITTED_EXTRA_KEY])}",
            file=sys.stderr,
        )

    if not result.get("ok"):
        print(json.dumps(pending_doc, indent=2, sort_keys=True))
        return EXIT_DATA_ERROR

    if args.fire and split_research:
        print(json.dumps(pending_doc, indent=2, sort_keys=True))
        print(
            "emit-dispatch-workflow: ERROR — --fire fires one script; the emit was split into "
            f"{len(result['parts'])} parts, none fired",
            file=sys.stderr,
        )
        return EXIT_DATA_ERROR

    if args.fire:
        from coordinator_core.ops.dispatch_emit.op import FiredDriftError, guard_against_fired_drift
        from coordinator_core.ops.workflow_fire.fire import ScriptNotFoundError

        expected_sha = _normalized_expected_sha(args.expect_script_sha256)
        if expected_sha is not None and expected_sha != str(result["sha256"]).lower():
            print(json.dumps(pending_doc, indent=2, sort_keys=True))
            print(
                f"emit-dispatch-workflow: ERROR — --expect-script-sha256 {expected_sha} does not match "
                f"the emitted script's sha256 {result['sha256']}; not fired",
                file=sys.stderr,
            )
            return EXIT_DATA_ERROR
        try:
            if expected_sha is None:
                guard_against_fired_drift(Path(result["path"]), result["sha256"])
            fire_record = _fire_or_hand_off(
                result["path"],
                cwd=str(repo_root) if repo_root else None,
                run_id=result.get("run_id"),
                expected=expected_sha,
            )
        except (FiredDriftError, ScriptNotFoundError) as exc:
            print(json.dumps(pending_doc, indent=2, sort_keys=True))
            if expected_sha is None:
                raise
            print(f"emit-dispatch-workflow: ERROR — {exc}", file=sys.stderr)
            return EXIT_DATA_ERROR
        except Exception:
            print(json.dumps(pending_doc, indent=2, sort_keys=True))
            raise
        pending_doc = {**pending_doc, "fire": fire_record}

    print(json.dumps(pending_doc, indent=2, sort_keys=True))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
