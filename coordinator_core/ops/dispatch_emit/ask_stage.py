"""dispatch.ask_stage: a plan or an XS sizing -> brief files, manifest.json and commit request.

Working files land under `RUN_DIR_ROOT/<run_id>/`: `briefs/<row>.md` (the plan route's row prompt) and
`commit-request.txt` (the `render_marker` line, empty when no row declares a path). Run records land
under `ask_contract.record_dir`: the minted spine, `pm-intent.md` and `manifest.json` (a `StageManifest` plus `head_sha`, ASCII JSON written by `reply_sidecar.write_reply`; the op replies the `reply_sidecar.handle_for` handle over it, never the manifest) and `stage-dirt.json` (`stage_dirt_snapshot`: the tree's dirt at stage, read by review prep). In-process file writes only; no git, no subprocess, so the
op holds the 500ms bar. Trap: unlike `compose_script`, the per-row pathspec is not
gitignore-filtered, because that filter spawns git.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import logging
from json.encoder import encode_basestring_ascii as _json_ascii
import os
import re
import shlex
import time
from functools import lru_cache, wraps
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Callable, Collection, Iterable, Mapping, Optional, Sequence

from coordinator_core.bash_guards import leg_attribution
from coordinator_core.bash_guards.leg_attribution import leg
from coordinator_core.frontmatter.primitives import read_fm_field_unquoted, split_frontmatter
from coordinator_core.git.git_state import head_branch
from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.testing.suite_run_record import read_head_sha
from coordinator_core.ops._path_guard import contained_path, safe_id
from coordinator_core.ops.dispatch_emit import (
    ask_stage_receipt,
    design_route,
    engine_identity,
    family_availability,
    reply_sidecar,
    stage_family,
    stage_family_binding,
)
from coordinator_core.ops.dispatch_emit.ask_contract import (
    ASK_TEXT_FILE,
    BELT_COMMISSIONS_OPEN,
    HALT_PARKED,
    PARK_SOURCE_REPLY_KEY,
    PARKED_REPLY_KEY,
    PM_INTENT_FILE,
    premise_ref,
    REGISTER_ROWS_UNCLAIMED_REFUSAL,
    RELAYED_ASK_FILE,
    RELAYED_ASK_HEADING,
    ROWS_DROPPED_WITHOUT_REASON,
    RUN_DIR_ROOT,
    SIZED_XS_FIELD,
    SPINE_SUFFIX,
    STOP_AFTER_FILE,
    STOP_AFTER_PLAN,
    GatedRow,
    ManifestRow,
    OwedRow,
    StageManifest,
    delivery_note_rel,
    park_discharged,
    record_dir,
    stamp_plan_phase,
    stamp_run_stage,
    stop_after_plan_live,
    stop_after_source,
    touch_run_activity,
    rulable_ids,
)
from coordinator_core.ops.dispatch_emit.agent_route import RouteAdmissionError, RouteTableError, route_rows
from coordinator_core.ops.dispatch_emit.premise_gate import EPISTEMIC_PREMISE, PREMISE_RECORD_BRIEF_LINE
from coordinator_core.ops.dispatch_emit.cross_repo_write_refusal import (
    CrossRepoWriteError,
    check_cross_repo_writes,
    gated_rows,
    slot_withheld_rows,
    own_gate_owners,
    provisioned_sibling_roots,
)
from coordinator_core.ops.dispatch_emit.commit_request import (
    ChunkCommit,
    CommitRequest,
    parse_marker,
    render_marker,
)
from coordinator_core.ops.dispatch_emit.credit_gate import (
    DOCS_CHUNK_ID,
    KEPT_REVIEW_CHUNK_ID,
    SIZING_CHUNK_ID,
)
from coordinator_core.ops.dispatch_emit import write_baseline as _write_baseline
from coordinator_core.bounded_io import IoIndeterminate
from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit.halted_run import halted_run_base
from coordinator_core.ops.dispatch_emit.fanout_cost import ASK_BRIEF_BASE_BYTES, ASK_UNITS_PER_AGENT, FanoutCost, Unit, propose_groups
from coordinator_core.ops.dispatch_emit.engine_owned_rows import engine_owner_rows
import coordinator_core.ops.dispatch_emit.emit  # noqa: F401  # must precede falsifier_integrity_phase: import cycle via land_run
from coordinator_core.ops.dispatch_emit.small_ask_lane import one_module_footprint
from coordinator_core.ops.dispatch_emit.falsifier_integrity_phase import (
    REVIEWER_AGENT_TYPE,
    review_inputs,
    review_specs,
)
from coordinator_core.ops.dispatch_emit.emit import (
    _REPO_ANCHOR_LINE,
    _runtime_root_marker,
    LAZY_BRIEFS_ABOVE_ROWS,
    resolve_agent_model,
    _EXECUTOR_AGENT_TYPE,
    _dispatch_report_path,
    _plan_deliverable_id,
    _plan_section_body,
    _dedupe_preserve_order,
    _AGENT_MODELS,
    _model_opt,
    _plan_id,
    _is_verification_row,
    _prompt_head,
    _row_agent_type,
    _row_prompt,
    _widen_with_test_candidates,
    check_unschedulable_rows,
    derive_plan_context,
)
from coordinator_core.ops.dispatch_emit.pathspec import (
    NoTestTargetError,
    NoWritesDeclaredError,
    _is_test_file,
    commit_pathspec_or_none,
    terminal_test_scope,
)
from coordinator_core.ops.dispatch_emit import run_cancel, run_lineage
from coordinator_core.ops.dispatch_emit.em_test_criterion import em_owed_test_criterion
from coordinator_core.ops.dispatch_emit.inventory_mint import strip_literal_pathspec
from coordinator_core.ops import scratch_delete
from coordinator_core.ops.requirement_register import pin_drift_reason, plan_pin_drift
from coordinator_core.ops.review_findings_ledger import LedgerError, targets_add
from coordinator_core.ops.dispatch_emit.request_validation import Field, validate_params
from coordinator_core.ops.dispatch_emit import halt_tree_evict, kept_work, requirements_ledger, resume_snapshot, row_returns, sibling_split
from coordinator_core.ops.dispatch_emit import set_aside_reports
from coordinator_core.ops.dispatch_emit.land_run import _DELIVERED_REPORT_RE, _UNDELIVERED_REPORT_RE
from coordinator_core.ops.dispatch_emit.selected_rows_contract import FENCE_KEY
from coordinator_core.ops.dispatch_emit.self_dr_discharge import discharge_clauses
from coordinator_core.ops.dispatch_emit.sizing_fire import ARM_XS, OUTSIDE_CREDIT_REASON, SizingFireRefused, load_sizing, resolve_arm, sizing_memo
from coordinator_core.ops.dispatch_emit.spine_read import (
    EM_OWNED_REASONS,
    FOREIGN_LANDED_REASON,
    InvalidChangeKindError,
    NON_DISPATCHABLE_DISPOSITIONS,
    SpineReadError,
    read_spine,
    with_canonical_disposition,
)
from coordinator_core.ops.dispatch_emit import review_floor, run_notes, run_order
from coordinator_core.ops.dispatch_emit.ask_exclusions import is_conditional
from coordinator_core.ops.dispatch_emit.requirements_ledger import NOTES_FILE
from coordinator_core.ops.dispatch_emit.wave_map import (
    _RUNTIME_ORDER_GATE_KINDS,
    _compute_held_out,
    _predecessors,
    build_waves,
    cap_waves,
    priority_report,
    dag_from_waves,
    transitive_dependents,
)
from coordinator_core.ops.dispatch_emit.spine_read import load_rows_memo as load_rows
from coordinator_core.ops._brief_premise import (
    check_brief_claims,
    render_contradicted,
    render_uncommitted,
)
from coordinator_core.ops.sizing_intake_contract import read_em_brief
from coordinator_core.telemetry import op_row_fields
from coordinator_core.session import record_homes

# Writes per-run staging files (manifest, commit-request) under a run dir, not a stamped artifact.
GENERATES = []

_PARAMS = (
    Field("run_id", "str", required=True),
    Field("plan_path", "str"),
    Field("sizing_path", "str"),
    Field("commit_sizing_path", "str"),
    Field("writes", "str_list"),
    Field("gated", "list"),
    Field("cross_repo_approved", "bool"),
    Field("session_id", "str"),
    Field("only_rows", "str_list"),
    Field("claim_register_rows", "bool"),
    Field("pivot_resume", "bool"),
    Field("kept_rows", "str_list"),
    Field("ledger_resume", "bool"),
    Field("retired_rows", "str_list"),
    Field("prime_review", "dict"),
    Field("materialise_wave", "str"),
    Field("research_belt_answers", "bool"),
    Field("review_only", "bool"),
)

#: One file under the run dir holding every deferred row brief (a JSON line per file: wave, repo-relative path, text).
BRIEFS_BATCH_FILE = "briefs.batch.jsonl"

__all__ = ["AskStageError", "stage", "scaffold_markers", "pm_intent_block", "relayed_ask_block", "manifest_payload"]

PM_INTENT_HEADING = "## PM intent (verbatim)"


_HARNESS_RELAY_MARKERS = (
    "[Workflow harness",
    "was relayed from the driving session",
    "<system-reminder>",
)


def _is_harness_relay(text: str) -> bool:
    """True when `text` is a harness-composed resume relay, not the PM's words."""
    head = text.lstrip()
    return any(head.startswith(m) for m in _HARNESS_RELAY_MARKERS) or _HARNESS_RELAY_MARKERS[1] in head[:400]


def pm_intent_block(sizing: Optional[Mapping], ask_text: Optional[str]) -> str:
    """The brief's head: the PM's own words (sizing `pm_verbatims`, else a PM-verbatim `intent`,
    plus the ask as submitted), the exit criterion, and the precedence rule. Never the EM's
    paraphrase: an `em-elaborated` intent is left out. Empty when no PM words are on record."""
    sizing = sizing or {}
    quotes = requirements_ledger.pm_words(sizing)
    if ask_text and ask_text.strip() and not _is_harness_relay(ask_text) and ask_text.strip() not in quotes:
        quotes.append(ask_text.strip())
    if not quotes:
        return ""
    lines = [PM_INTENT_HEADING, ""]
    for q in quotes:
        lines.extend("> " + ln if ln else ">" for ln in q.splitlines())
        lines.append("")
    criterion = sizing.get("exit_criterion")
    statement = criterion.get("statement") if isinstance(criterion, Mapping) else None
    if isinstance(statement, str) and statement.strip():
        lines.extend([f"Exit criterion: {statement.strip()}", ""])
    lines.append(
        "These words are the outcome you are held to; design the change that makes each of them "
        "literally true. Where the brief below, a plan, a memo or in-repo doctrine reads narrower "
        "than these words or against them, these words win: keep the ask and name the conflict in "
        "your report."
    )
    return "\n".join(lines) + "\n"


def relayed_ask_block(relayed_text: Optional[str]) -> str:
    """The brief's relayed-ask section, below the PM-intent block and never inside it: an EM's
    relay of the ask, stated as not the PM's words. Empty when nothing was relayed."""
    if not relayed_text or not relayed_text.strip():
        return ""
    lines = [RELAYED_ASK_HEADING, ""]
    for ln in relayed_text.strip().splitlines():
        lines.append("> " + ln if ln else ">")
    lines.extend([
        "",
        "An agent relayed this ask; it is not the PM's own wording. Serve it, and where the PM's "
        "verbatim words above (or in the sizing) read differently, the PM's words outrank it.",
    ])
    return "\n".join(lines) + "\n"


REVISIONS_HEADING = "## Revisions sent while the run was in flight"


def revisions_block(root: Path, run_id: str, ledger: Optional[requirements_ledger.Ledger] = None) -> str:
    """The brief's section of every register row a `workflow.revise` added to the run, in arrival
    order: the ledger judges each, so an executor not told of one can only fail it. Empty when none.
    `ledger`, when given, is the one `requirements_ledger.bind` just built from the rows it left on disk:
    the register is not re-read or re-parsed."""
    if ledger is None:
        try:
            ledger = requirements_ledger.read_ledger(root, requirements_ledger.run_dir(root, run_id))
        except requirements_ledger.LedgerRefused:
            return ""
    items = [i for i in ledger.items if i.origin == requirements_ledger.ORIGIN_REVISION] if ledger else []
    if not items:
        return ""
    lines = [REVISIONS_HEADING, ""]
    for item in items:
        tag = ", ".join(p for p in (item.at, f"from {item.sender}" if item.sender else "") if p)
        lines.append(f"{item.id} ({tag}):" if tag else f"{item.id}:")
        lines.extend("> " + ln if ln else ">" for ln in item.text.strip().splitlines())
        lines.append("")
    lines.append(
        "These are requirements of this run, relayed by an EM or peer, not the PM's words. Deliver "
        "each one your row serves; a later revision governs over an earlier item it changes."
    )
    return "\n".join(lines) + "\n"


XS_LEDGER_HEADING = "## Requirements and notes this run is also judged against"


def xs_ledger_block(root: Path, run_id: str, ledger: Optional[requirements_ledger.Ledger], carried: str) -> str:
    """The XS brief's remaining ledger rows and live revise notes, in arrival order: each one `carried`,
    the brief text already composed, does not hold. An XS executor reads no ledger or notes file. Empty when none."""
    seen = "\n".join(ln[2:] if ln.startswith("> ") else "" if ln == ">" else ln for ln in carried.splitlines())
    withheld = {str(w.get("id")) for w in ledger.withheld} if ledger else set()
    entries = [
        (f"{item.id} ({item.origin}{f', from {item.sender}' if item.sender else ''})", item.text.strip())
        for item in (ledger.items if ledger else ())
        if item.id not in withheld and item.origin != requirements_ledger.ORIGIN_PLAN_ROW
    ]
    run_dir = requirements_ledger.run_dir(root, run_id)
    entries += list(zip(
        (f"{i} (revise note)" for i in requirements_ledger.note_ids(run_dir)),
        (n.strip() for n in requirements_ledger.read_notes(run_dir)),
    ))
    lines: list[str] = []
    for tag, text in entries:
        if text and text not in seen:
            lines += [f"{tag}:", *("> " + ln if ln else ">" for ln in text.splitlines()), ""]
    if not lines:
        return ""
    return "\n".join([XS_LEDGER_HEADING, "", *lines]) + (
        "PM words outrank this brief; a later revision governs over an earlier item it changes. "
        "Deliver each one your row serves.\n"
    )


def em_brief_block(sizing: Optional[Mapping], root: Optional[Path] = None, base_ref: Optional[str] = None) -> str:
    """The brief's EM-diagnosis section (the sizing's `em_analysis.em_brief`), marked as not the
    PM's words and placed below the PM-intent and relayed-ask blocks. Empty when none is recorded.
    With ``root``, the brief's tree-contradicted claims follow as CONTRADICTED lines, then the
    claims only the working tree satisfies as UNCOMMITTED lines; a claim that held at ``base_ref``
    (the run base, what the tree held before the run wrote) is neither."""
    brief = read_em_brief(sizing) if isinstance(sizing, Mapping) else None
    if not brief:
        return ""
    block = f"## EM diagnosis (not the PM's words)\n\n{brief}\n"
    if root is not None:
        rows = check_brief_claims(brief, root, base_ref)
        for flagged in (render_contradicted(rows), render_uncommitted(rows)):
            if flagged:
                block += f"\n{flagged}\n"
    return block


def _run_sizing_rel(sizing_rel: Optional[str], plan_text: str) -> Optional[str]:
    if sizing_rel:
        return sizing_rel
    split = split_frontmatter(plan_text)
    return read_fm_field_unquoted(split.fm_text, "sizing_object") if split else None


#: Plan-row dispositions that are this run's requirement (the plan's `do` grouping).
_MINTED_DISPOSITIONS = ("open", "coded", "delivered_elsewhere")


def _run_sizing(root: Path, rel: Optional[str]) -> Optional[dict]:
    if not rel:
        return None
    try:
        return load_sizing(root, rel)
    except (SizingFireRefused, OSError, ValueError):
        return None


DELIVERY_NAMED_NOTE = re.compile(r"DELIVERY[^/]*\.md", re.IGNORECASE)
_DOC_TARGET_SUFFIX = re.compile(r"(?::\d+(?:-\d+)?|#.*)$")


def doc_writes(run_id: str, sizing: Optional[Mapping]) -> tuple[str, ...]:
    """The docs stage's declared write set: the run's delivery note, then every path the sizing
    names in `doc_consumers` and `ask_conflicts` (a `:<line>` or `#<anchor>` suffix stripped),
    plus any `DELIVERY*.md` the sizing's `writes` names (the delivery note the ask asked for, at
    its named path). A sizing or plan path is never one -- those stay process records."""
    sizing = sizing or {}
    raw = [p for p in sizing.get("doc_consumers") or [] if isinstance(p, str)]
    raw += [
        c.get("path") for c in sizing.get("ask_conflicts") or []
        if isinstance(c, Mapping) and isinstance(c.get("path"), str)
    ]
    raw += [
        w for w in sizing.get("writes") or []
        if isinstance(w, str) and DELIVERY_NAMED_NOTE.match(PurePosixPath(w.strip()).name)
    ]
    from coordinator_core.session.record_homes import home_dir

    process = (PurePosixPath(home_dir(".", "sizings")).as_posix() + "/", "docs/plans/")
    out = [delivery_note_rel(run_id)]
    for entry in raw:
        rel = PurePosixPath(_DOC_TARGET_SUFFIX.sub("", entry.strip()).replace("\\", "/")).as_posix()
        if (
            rel and rel != "." and not PurePosixPath(rel).is_absolute() and ".." not in PurePosixPath(rel).parts
            and not rel.startswith(process) and rel not in out
        ):
            out.append(rel)
    return tuple(out)


def _reviewable(declared: Sequence[str], root: Optional[Path] = None) -> tuple[str, ...]:
    """The declared paths a reviewer can read a product diff for. Bookkeeping and scratch writes
    (audits, state, plans) freeze no reviewable diff, so a run declaring only those has an empty
    list and the composed script skips the review wave instead of halting at review prep. With
    ``root``, a path that is a directory in the tree is dropped too: the list is files only."""
    from coordinator_core.ops.review_stamp import PRODUCT_FILE_EXCLUDED_PREFIXES

    skip = (*PRODUCT_FILE_EXCLUDED_PREFIXES, "scratch/")
    return tuple(
        p for p in declared
        if not p.replace("\\", "/").removeprefix("./").startswith(skip)
        and not (root is not None and (root / p).is_dir())
    )


def _widen_with_existing_tests(paths: Sequence[str], root: Path, probes: Optional[dict] = None) -> list[str]:
    """`paths` verbatim, plus each stem-derived test candidate that is a file in the tree.
    A candidate absent from the tree is never emitted: only a declared path may name a file to be created.
    `probes` is the caller's call-scoped stat memo: a per-row caller shares one dict across the batch."""
    from coordinator_core.ops.dispatch_emit.pathspec import _memo_is_file

    probes = {} if probes is None else probes
    root_s = str(root)
    declared = list(paths)
    keep = set(declared)
    return [
        p for p in _widen_with_test_candidates(declared, root, probes)
        if p in keep or _memo_is_file(root_s, strip_literal_pathspec(p), probes)
    ]


_PY_INTERP = r"(?:[^\s`]*[/\\])?(?:python[\d.]*|py)(?:\.exe)?"
_SUITE_MUTEX_PREFIX = (
    rf"(?:{_PY_INTERP}[ \t]+)?(?:[^\s`]*[/\\])?with-suite-mutex(?:\.cmd|\.ps1)?"
    r"(?:[ \t]+--?[\w-]+(?:[ \t]+[^-\s`][^\s`]*)?)*[ \t]+--[ \t]+"
)
_PYTEST_COMMAND = re.compile(
    r"(?:^|`)[ \t]*(?:\$[ \t]+)?"
    rf"(?:{_SUITE_MUTEX_PREFIX})?"
    rf"(?:(?:{_PY_INTERP}[ \t]+-m|uv[ \t]+run)[ \t]+)?"
    r"pytest[ \t]+([^`\n;&|]+)",
    re.MULTILINE,
)
_EXIT_CRITERIA_HEADING = re.compile(r"^##\s+(Exit criteria\b[^\n]*?)\s*$", re.MULTILINE)
_UE_TARGET_TOKEN = re.compile(r"(?<![\w:/.-])ue:[^\s`'\"<>]+::[^\s`'\"<>]+")


def _declared_ue_targets(section: str, root: Path) -> tuple[str, ...]:
    """`ue:<uproject>::<filter>` tokens named in `section`, each validated by `parse_ue_target` with a
    repo-relative `.uproject` inside `root`; invalid tokens are dropped. They ride `manifest.test_targets`
    to the host headless leg."""
    from coordinator_core.ue_automation.headless_contract import parse_ue_target

    found: dict[str, None] = {}
    for token in _UE_TARGET_TOKEN.findall(section):
        token = token.rstrip(".,;)")
        try:
            uproject, test_filter = parse_ue_target(token)
        except ValueError:
            continue
        rel = uproject.replace("\\", "/")
        path = PurePosixPath(rel)
        if (
            not re.fullmatch(r"(?:\./)?[\w. -]+(?:/[\w. -]+)*", rel)
            or path.suffix.lower() != ".uproject"
            or ".." in path.parts
            or not contained_path(root / path, [root])
        ):
            continue
        found[f"ue:{path.as_posix()}::{test_filter}"] = None
    return tuple(found)


def _declared_target(token: str, root: Path, *, any_runner: bool = False) -> Optional[str]:
    """The repo-relative POSIX form of one declared target, else None. A node ID (`file.py::test_x`) keeps its
    node whole; the file part must stay inside `root`. A `.py` file part must be a test module; with
    `any_runner` a non-`.py` file part is admitted so it reaches the test leg's declared JS/TS runner."""
    file_part, sep, node = token.partition("::")
    rel = file_part.replace("\\", "/")
    if not re.fullmatch(r"(?:\./)?[\w. -]+(?:/[\w. -]+)*", rel):
        return None
    node_suffix = sep + node if node else ""
    if any(ord(c) < 32 for c in node_suffix):
        return None
    path = PurePosixPath(rel)
    if ".." in path.parts or not contained_path(root / path, [root]):
        return None
    if path.suffix == ".py" or not any_runner:
        if not _is_test_file(path):
            return None
    elif not path.suffix:
        return None
    return path.as_posix() + node_suffix


def _sizing_test_targets(sizing: Optional[Mapping], root: Path) -> tuple[str, ...]:
    """The run sizing's `test_targets:` list, each entry validated as a plan-declared target is; invalid and
    duplicate entries are dropped."""
    raw = (sizing or {}).get("test_targets")
    if not isinstance(raw, (list, tuple)):
        return ()
    targets: dict[str, None] = {}
    for item in raw:
        target = _declared_target(item, root, any_runner=True) if isinstance(item, str) else None
        if target:
            targets[target] = None
    return tuple(targets)


def _declared_pytest_targets(
    plan_text: str, root: Path, sizing: Optional[Mapping] = None, source: Optional[list] = None
) -> tuple[str, ...]:
    """Return repo-relative pytest targets named by commands in the plan's Test surface,
    else in its first `## Exit criteria...` section; the first section yielding targets wins.
    A node ID (`file.py::test_x`) is kept whole; its file part is validated as a file target is.
    With none named there, the run sizing's `test_targets:` list is read instead; it may name a non-pytest
    file (e.g. a vitest spec), which runs through the repo's declared JS/TS runner; with none declared the test
    leg refuses it typed test-runner-undeclared. `source`, when given, receives `"plan"` or `"sizing"`, the
    place the returned targets were read from."""
    from coordinator_core.bash_guards._heavy_command_class import _pytest_targets

    headings = ["Test surface"]
    exit_heading = _EXIT_CRITERIA_HEADING.search(plan_text)
    if exit_heading:
        headings.append(exit_heading.group(1))
    for heading in headings:
        section = _plan_section_body(plan_text, heading)
        if not section:
            continue
        targets: dict[str, None] = {}
        for args in _PYTEST_COMMAND.findall(re.sub(r"\\[ \t]*\n[ \t]*", " ", section)):
            lexer = shlex.shlex(args, posix=True)
            lexer.whitespace_split = True
            lexer.escape = ""
            try:
                operands = _pytest_targets(list(lexer))
            except ValueError:
                continue
            for token in operands:
                target = _declared_target(token, root)
                if target:
                    targets[target] = None
        for ue_target in _declared_ue_targets(section, root):
            targets[ue_target] = None
        if targets:
            if source is not None:
                source.append("plan")
            return tuple(targets)
    if source is not None:
        source.append("sizing")
    return _sizing_test_targets(sizing, root)


def _test_scope(waves, root: Path, probes: Optional[dict] = None) -> tuple[tuple[str, ...], Optional[dict]]:
    """(test targets, None), or ((), the typed no-target record) when the locator maps no
    testable write to a runnable target -- e.g. a .ts-only spine in a repo whose tests it cannot
    see. Never a crash and never a silent pass: the run reads its tests as degraded.
    `probes` is the caller's call-scoped stat memo, shared with the other test-scope passes."""
    try:
        scope = tuple(terminal_test_scope(waves, repo_root=root, probes=probes))
        if scope:
            return scope, None
        from coordinator_core.ops.dispatch_emit.pathspec import _declared_paths

        # trap: a C++ write keeps the `tests_not_run` halt unless an EM-owed criterion discharges it.
        if any(_is_cpp_target(p) for wave in waves for row in wave for p in _declared_paths(row)):
            return (), None
        # invariant: an empty scope without a raise means no testable surface was written; the compose
        # gate halts `tests_not_run` on empty targets with no record, so the legitimate empty carries one.
        return (), {
            "reason": "spine writes no testable surface; no test is in scope",
            "unmapped_paths": [],
            "testable_omissions": [],
        }
    except NoTestTargetError as exc:
        return (), {
            "reason": str(exc),
            "unmapped_paths": list(exc.unmapped_paths),
            "testable_omissions": list(exc.testable_omissions),
        }
    except NoWritesDeclaredError as exc:
        return (), {"reason": str(exc), "unmapped_paths": [], "testable_omissions": []}


_ASK_TEST_TOKEN = re.compile(r"[\w./-]+\.py(?:::[\w\[\]-]+)?")


def _ask_named_tests(ask_text: Optional[str], root: Path) -> tuple[str, ...]:
    """Test paths the ask text names that validate as declared targets and exist under `root`."""
    found: dict[str, None] = {}
    for token in _ASK_TEST_TOKEN.findall(ask_text or ""):
        target = _declared_target(token, root)
        if target and (root / target.split("::", 1)[0]).is_file():
            found[target] = None
    return tuple(found)


_CPP_SUFFIXES = (".cpp", ".h", ".hpp", ".inl")


def _is_cpp_target(target: str) -> bool:
    """A C++ test target: pytest collects zero from it, so it never reaches the pytest leg."""
    return target.split("::", 1)[0].lower().endswith(_CPP_SUFFIXES)


def _unauthored_tests(
    root: Path, raw_by_id: Mapping[str, Mapping], staged_ids: Collection[str],
    remaining_rows: Sequence[Mapping], targets: Sequence[str],
) -> list[dict[str, str]]:
    """`{path, row, grant}` for each selected test file that is absent and written only by a row this run
    does not stage. A staged row authors its files, a `needs_slot` one included: only its process waits
    on the slot. `grant` says what lets the unstaged row run."""
    selected = {t.split("::", 1)[0] for t in targets}
    staged_writes = {
        w for rid in staged_ids
        for w in (raw_by_id.get(rid) or {}).get("writes") or () if isinstance(w, str)
    }
    out: dict[str, dict[str, str]] = {}
    for left in remaining_rows:
        rid, reason = str(left.get("id")), str(left.get("reason") or "")
        if reason in ("retired", "memo-close"):
            continue
        for path in (raw_by_id.get(rid) or {}).get("writes") or ():
            if path not in selected or path in staged_writes or (root / path).exists():
                continue
            grant = f"the row running: {reason}" + (f" ({left['detail']})" if left.get("detail") else "")
            out.setdefault(path, {"path": path, "row": rid, "grant": grant})
    return list(out.values())


def _wave_test_scopes(waves, root: Path, probes: Optional[dict] = None) -> dict[str, tuple[str, ...]]:
    """Cumulative declared test scope per non-last wave, keyed by the wave number rows carry.
    A wave whose cumulative scope is empty has no key: nothing to wait on before its checkpoint.
    `probes` is the caller's call-scoped stat memo, shared with `_widen_with_existing_tests`."""
    from coordinator_core.ops.dispatch_emit.pathspec import (
        _candidate_target_strings, _declared_paths, _is_test_file, _memo_is_file,
    )
    from coordinator_core.ops.dispatch_emit.spine_read import UNDECLARED
    from coordinator_core.ops.doc_registry import resolve_test_locator_config

    # Each written path's test target is a step function of the prefix: resolved once, replayed per
    # wave. Equals `terminal_test_scope(waves[:k+1])` per prefix (pinned by test_ask_stage).
    n = len(waves) - 1
    first_wave: dict[str, int] = {}
    first_decl = None
    for i, wave in enumerate(waves[:n]):
        for row in wave:
            if first_decl is None and row.writes is not UNDECLARED:
                first_decl = i
            for p in _declared_paths(row):
                first_wave.setdefault(p, i)
    if first_decl is None:
        return {}
    suffixes = tuple(resolve_test_locator_config(str(root)).test_locator_suffixes)
    stripped = tuple(s.lstrip("*") for s in suffixes)
    root_s, memo = str(root), ({} if probes is None else probes)
    events: dict[int, list[tuple[str, Optional[str]]]] = {}
    for path, fw in first_wave.items():
        candidate = PurePosixPath(path)
        if _is_test_file(candidate) or any(path.endswith(s) for s in stripped):
            steps = [(fw, candidate.as_posix())]
        else:
            avail = []
            for idx, c in enumerate(_candidate_target_strings(candidate, suffixes)):
                a = 0 if _memo_is_file(root_s, c, memo) else first_wave.get(c)
                if a is not None:
                    avail.append((max(a, fw), idx, c))
            steps, best = [(fw, None)], None
            for t in sorted({a for a, _, _ in avail}):
                pick = min((idx, c) for a, idx, c in avail if a <= t)
                if pick != best:
                    best = pick
                    steps.append((t, pick[1]))
        for t, target in steps:
            events.setdefault(t, []).append((path, target))
    cur: dict[str, Optional[str]] = {}
    out: dict[str, tuple[str, ...]] = {}
    for k in range(n):
        for path, target in events.get(k, ()):
            cur[path] = target
        if k >= first_decl:
            scope = tuple(dict.fromkeys(t for t in cur.values() if t is not None))
            if scope:
                out[str(k)] = scope
    return out


# Mirrors DoE's coordinator/lib/plan_scaffold_markers.py; agent-klabauter never imports DoE's tree.
_SCAFFOLD_MARKERS = (
    ("PLACEHOLDER", re.compile(r"\bPLACEHOLDER\b")),
    ("<REPLACE:", re.compile(r"<REPLACE:")),
    ("path/to/file", re.compile(r"path/to/file")),
)


def scaffold_markers(text: str) -> dict[str, int]:
    """Marker -> first 1-based line carrying it; `#` YAML comment lines are template docs, skipped."""
    found: dict[str, int] = {}
    for n, line in enumerate(text.splitlines(), 1):
        stripped = line.lstrip()
        if stripped.startswith("#") and not stripped.startswith("##"):
            continue
        for name, rx in _SCAFFOLD_MARKERS:
            if name not in found and rx.search(line):
                found[name] = n
    return found


from coordinator_core.ops.dispatch_emit.ask_stage_blocks import AskStageError, served_rows_block  # noqa: E402


def _write(path: Path, text: str) -> None:
    """Write `text` to `path`, creating its directory only when the first write finds it missing."""
    data = text.encode("utf-8")
    target = os.fspath(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(target, flags, 0o666)
    except FileNotFoundError:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(target, flags, 0o666)
    try:
        view = memoryview(data)
        while view:  # os.write may accept fewer bytes than offered
            view = view[os.write(fd, view):]
    finally:
        os.close(fd)


def _row_ruling_refusal(root: Path, raw: Mapping, sizing_rel: Optional[str]) -> Optional[str]:
    """The refusal when a plan row's own title, body or acceptance (not the PM words the brief quotes)
    tells the worker to relax, contradict or mis-cite a standing PM verbatim or ruling."""
    return _row_ruling_judgement(root, raw, sizing_rel)[0]


def _row_ruling_judgement(
    root: Path, raw: Mapping, sizing_rel: Optional[str], *,
    source_path: Optional[str] = None, source_text: Optional[str] = None, row_id: Optional[str] = None,
) -> tuple[Optional[str], Optional[str]]:
    """`(refusal, text_sha256)` for a plan row: the hash is sha256 of the joined title/body/acceptance
    text the gate judged (utf-8), present on a pass as well as a refusal, None for a row with no text."""
    from coordinator_core.ops.dispatch_emit.ask_brief import ruling_refusal

    text = "\n\n".join(str(raw.get(k) or "") for k in ("title", "body", "acceptance") if raw.get(k))
    if not text.strip():
        return None, None
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    refusal = ruling_refusal(
        root, text, sizing=sizing_rel, source_path=source_path, source_text=source_text, row_id=row_id,
    )
    return refusal, digest


def materialise_briefs(root: Path, run_id: str, wave: int) -> int:
    """Write the per-row brief files the stage deferred for `wave` from the run's batched file, byte-identical to
    an eager write; returns the count written (0: nothing deferred). Idempotent."""
    run_dir = contained_path(root / RUN_DIR_ROOT / run_id, [root / RUN_DIR_ROOT])
    if run_dir is None:
        raise ValueError(f"run dir for {run_id!r} escapes {RUN_DIR_ROOT}")
    try:
        raw = (run_dir / BRIEFS_BATCH_FILE).read_bytes().decode("utf-8")
    except FileNotFoundError:
        return 0
    written = 0
    for line in raw.split("\n"):
        if not line:
            continue
        rec = json.loads(line)
        if rec["wave"] == wave:
            _write(root / rec["path"], rec["text"])
            written += 1
    return written


# Resolved roots and directories are memoized per `stage` call (cleared at its entry): a directory
# swapped for a symlink or junction keeps its first answer only within one call.
@lru_cache(maxsize=8)
def _resolved_root(root: Path) -> Path:
    return root.resolve()


@lru_cache(maxsize=4096)
def _resolved_dir(directory: Path) -> Path:
    return directory.resolve()


@lru_cache(maxsize=4096)
def _rel_dir(root: Path, directory: Path) -> str:
    """The resolved `directory` relative to the resolved `root`, as posix with a trailing `/` ("" for the root itself)."""
    rel = _resolved_dir(directory).relative_to(_resolved_root(root)).as_posix()
    return "" if rel == "." else rel + "/"


def _rel(root: Path, path: Path) -> str:
    """`path` relative to the resolved `root`. A leaf that is not a symlink resolves through its memoized
    parent: one realpath per directory, not per row."""
    if path.is_absolute() and path.name not in ("", "..") and not os.path.islink(path):
        return _rel_dir(root, path.parent) + path.name
    return path.resolve().relative_to(_resolved_root(root)).as_posix()


def _report_files(root: Path, directory: str, listings: dict) -> frozenset:
    """The regular-file names in `root/directory`, listed once per `listings` (the caller's call-scoped memo)."""
    names = listings.get(directory)
    if names is None:
        try:
            with os.scandir(root / directory) as it:
                names = frozenset(e.name for e in it if e.is_file())
        except OSError:
            names = frozenset()
        listings[directory] = names
    return names


def _set_aside_prior_report(root: Path, report_rel: str, listings: Optional[dict] = None) -> Optional[str]:
    """Rename a row report left by an earlier run to `<row id>.prior.md` beside it, replacing an
    older one, and return that repo-relative path; None when no report sits there. Rename only.
    Trap: without this a refired executor finds its own report and replays it.
    `listings`, when given, is the caller's call-scoped memo: the report directory is listed once, not
    stat-ed per row (a report appearing mid-call is not seen)."""
    report = root / report_rel
    if listings is not None:
        directory, _, name = report_rel.rpartition("/")
        if name not in _report_files(root, directory, listings):
            return None
    elif not report.is_file():
        return None
    prior = report.with_name(report.stem + ".prior.md")
    report.replace(prior)
    return _rel(root, prior)


#: Manifest and reply key: the archives a stage could not accept as a row's report.
SET_ASIDE_REPORTS_KEY = "set_aside_reports"


def _prior_report_rel(root: Path, report_rel: str) -> str:
    """The `<row id>.prior.md` path `_set_aside_prior_report` renames `report_rel` to."""
    report = root / report_rel
    return _rel(root, report.with_name(report.stem + ".prior.md"))


def _set_aside_lineage(root: Path, run_id: str, kept_run: str = "") -> list:
    """`set_aside_reports.lineage_dirs`, plus the kept run's record dir when the chain does not name it."""
    return set_aside_reports.lineage_dirs(root, run_id, (kept_run,) if kept_run else ())


def _note_set_aside(found: dict, row_id: str, restored: "set_aside_reports.Restored") -> None:
    """Keep a refused verdict for the stage reply: one naming an archive, or an unreadable record. A row
    that never had a report has neither."""
    refused = restored.verdict not in (set_aside_reports.RESTORED, set_aside_reports.LIVE)
    if refused and (restored.archive or set_aside_reports.FILE in restored.detail):
        found[row_id] = {
            "row": row_id, "verdict": restored.verdict, "archive": restored.archive, "detail": restored.detail
        }


def _restore_not_run(
    root: Path, dirs: Sequence[Path], reports: Mapping[str, str], found: dict, kept: Collection[str] = ()
) -> None:
    """Restore each of `reports` (row id to report path) that has no live report; `kept` names the rows the stage
    proved kept. A row with a live report afterwards drops any refusal an earlier stage noted in `found`."""
    for row_id, report_rel in reports.items():
        found.pop(row_id, None)
        if not (root / report_rel).is_file():
            _note_set_aside(
                found, row_id, set_aside_reports.restore(root, dirs, row_id, report_rel, kept=row_id in kept)
            )


def _set_aside_reports_for_launch(root: Path, record: Path, launched: Sequence[tuple[str, str]]) -> list:
    """Hash, record, then rename each launched row's live report. Returns `(report, prior)` paths
    renamed, for `_undo_set_aside`; undoes its own renames before raising."""
    done: list = []
    try:
        for row_id, report_rel in launched:
            report = root / report_rel
            if not report.is_file():
                continue
            set_aside_reports.record(
                record, row_id, report_rel, _prior_report_rel(root, report_rel), report.read_bytes()
            )
            prior = _set_aside_prior_report(root, report_rel)
            if prior:
                done.append((report, root / prior))
    except BaseException:
        _undo_set_aside(done)
        raise
    return done


def _undo_set_aside(done: Sequence[tuple[Path, Path]]) -> None:
    """Put each renamed report back; one that cannot move is logged, so the rest still do."""
    for report, prior in done:
        try:
            if not report.exists():
                prior.replace(report)
        except OSError:
            logging.getLogger(__name__).warning("could not put %s back at %s", prior, report, exc_info=True)


def _undo_not_run(record: Path, before: Optional[Collection[str]]) -> None:
    if before is None:
        return
    try:
        set_aside_reports.mark_not_run(record, before)
    except (OSError, ValueError):
        logging.getLogger(__name__).warning("could not put the not_run rows of %s back", record, exc_info=True)


def _is_review_only(root: Path, sizing_rel: Optional[str], flag: bool) -> bool:
    from coordinator_core.ops.dispatch_emit import pending_oracle

    return flag or bool(sizing_rel and pending_oracle.sizing_scope(root, sizing_rel) == pending_oracle.REVIEW_ONLY_SCOPE)


def _restore_staged_set_asides(root: Path, run_id: str, record: Path, params: Mapping) -> list:
    """For an already-staged run: restore the reports of the rows its manifest does not launch (the
    recorded `not_run` rows, the `kept_from` rows and, review-only with no record yet, every executor
    row) and return the refused archives, the stage's own included. Never raises."""
    manifest = _recorded_manifest(record) or {}
    found = {
        str(e.get("row")): dict(e) for e in manifest.get(SET_ASIDE_REPORTS_KEY) or () if isinstance(e, Mapping)
    }
    try:
        marker = parse_marker((root / str(manifest["marker_path"])).read_text(encoding="utf-8"))
        reports = {c.id: c.report for c in marker.chunks if c.report} if marker else {}
        rows = [r for r in manifest.get("rows") or () if isinstance(r, Mapping)]
        recorded = set_aside_reports.not_run(record)
        kept = {str(r.get("id")): str(r.get("kept_from")) for r in rows if r.get("kept_from")}
        ids = set(recorded) | set(kept)
        sizing_rel = (
            params.get("sizing_path") or params.get("commit_sizing_path") or _recorded_sizing_rel(root, run_id)
        )
        if not (record / set_aside_reports.FILE).is_file() and _is_review_only(
            root, sizing_rel, bool(params.get("review_only"))
        ):
            ids |= {str(r.get("id")) for r in rows if r.get("agent_type") != REVIEWER_AGENT_TYPE}
        if ids != set(recorded):
            set_aside_reports.mark_not_run(record, ids)
        _restore_not_run(
            root, set_aside_reports.lineage_dirs(root, run_id, kept.values()),
            {i: reports[i] for i in sorted(ids) if i in reports}, found, kept,
        )
    except (OSError, ValueError, KeyError):
        logging.getLogger(__name__).warning("restoring set-aside reports of %s failed", run_id, exc_info=True)
    return list(found.values())


def _kept_row_holds(
    root: Path,
    snap: Optional[resume_snapshot.Snapshot],
    row_id: str,
    report_rel: str,
    stranded_out: Optional[list] = None,
    run_id: str = "",
    found: Optional[dict] = None,
) -> bool:
    """True when the gate's snapshot names `row_id` kept, the kept run's `kept.json` fingerprints
    still match the tree, no live note names the row, and the row's report reads DONE. A report an
    earlier stage set aside is restored first; a refused archive is noted in `found`. `stranded_out`, when
    given, is extended with the kept run's stranded siblings found after the restore.
    Never raises: any unreadable fact is False and the row stages as a fresh execute."""
    if snap is None or not snap.kept_run or row_id not in snap.kept:
        return False
    try:
        run_dir = record_dir(root, snap.kept_run)
        # evicted bytes back first: kept.json fingerprints read them
        restored = halt_tree_evict.restore_own_delta(root, run_dir, snap.kept_run)
        if any(item["status"] == "skipped" for item in restored.values()):
            return False  # a fenced path stays evicted: the row stages as a fresh execute
        if stranded_out is not None:
            from coordinator_core.ops.dispatch_emit.ask_stage_plan import stranded_after_restore

            stranded_out.extend(stranded_after_restore(root, run_dir))
        entry = kept_work.read(run_dir)["chunks"].get(row_id)
        if not kept_work.still_kept(root, entry, requirements_ledger.read_notes(run_dir), row_id, record_dir=run_dir):
            return False
        if not entry.get("paths"):
            return True  # writes-empty: DONE-ness was read from the persisted return
        if not (root / report_rel).is_file():
            got = set_aside_reports.restore(
                root, _set_aside_lineage(root, run_id, snap.kept_run), row_id, report_rel, kept=True
            )
            if found is not None:
                _note_set_aside(found, row_id, got)
        text = (root / report_rel).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return False
    return bool(_DELIVERED_REPORT_RE.search(text)) and not _UNDELIVERED_REPORT_RE.search(text)


def _refire_prior(record: Path, snap: Optional[resume_snapshot.Snapshot]) -> str:
    """The halted run this stage resumes: the run.json `resumed_from`, else the snapshot's kept run; "" for a fresh run."""
    prev = (requirements_ledger.read_run(record) or {}).get(requirements_ledger.RESUMED_FROM_FIELD)
    if isinstance(prev, str) and safe_id(prev):
        return prev
    return snap.kept_run if snap is not None and snap.kept_run else ""


_FREE_TEXT_SOURCE = "the plan row text"


def _unnamed_family(
    root: Path, sizing: Optional[Mapping], ask_text: Optional[str],
    relayed_text: Optional[str], raw_by_id: Mapping[str, Mapping], refire_prior: str,
) -> tuple[str, str, bool]:
    """(family, source, structured) for a sizing carrying no `family` whose predecessor run, superseded
    run or sizing, or free text names a non-claude one; ("", "", False) when none does. `structured` is
    True for a recorded family (inherit it), False for free text (advise only). Never raises."""
    from coordinator_core.ops.dispatch_emit.ask_fanout import named_family

    analysis = (sizing or {}).get("em_analysis")
    analysis = analysis if isinstance(analysis, Mapping) else {}
    texts = [str(v) for v in ((sizing or {}).get("intent"), analysis.get("em_brief"), analysis.get("relayed_text"), ask_text, relayed_text) if v]
    texts += [str(raw.get(k)) for raw in raw_by_id.values() for k in ("title", "body") if raw.get(k)]
    family, source = named_family(root, texts, (refire_prior,) if refire_prior else ())
    return family, source, bool(family) and source != _FREE_TEXT_SOURCE


def _refire_notes(root: Path, run_id: str, prior: str) -> list[dict]:
    """Live revise notes of this run and its halted predecessor (op.py's `_live_carried_notes`); [] when unreadable."""
    from coordinator_core.ops.dispatch_emit.op import _live_carried_notes

    try:
        return _live_carried_notes(root, run_id, prior or None)
    except (requirements_ledger.LedgerRefused, OSError, ValueError):
        return []


def _declared_writes(row) -> list:
    """The row's declared writes; `[]` while they are the UNDECLARED sentinel (no paths yet)."""
    return row.writes if isinstance(row.writes, (list, tuple)) else []


def _verify_inherited_done(root: Path, run_id: str, prior: str, record: Path, added: Sequence[str], rows) -> None:
    """Check the DONE rows a refire just inherited against the live tree; a verifier failure reopens every one."""
    if not added:
        return
    from coordinator_core.ops.dispatch_emit import inherited_done_verify

    log = logging.getLogger(__name__)
    writes = {r.id: [w for w in _declared_writes(r) if isinstance(w, str)] for r in rows}
    try:
        verdicts = inherited_done_verify.verify(root, run_id, prior, added, writes)
        log.info("run %s inherited DONE rows from %s: %s", run_id, prior, verdicts)
    except Exception:  # noqa: BLE001 -- no row is counted done on returns.json alone
        log.warning("run %s could not verify inherited rows %s; reopening them", run_id, list(added), exc_info=True)
        inherited_done_verify.drop_returns(record, added)


def _note_names_row(notes: Sequence[dict], row_id: str, writes: object) -> bool:
    """True when a live note names the row by id or names one of its writes."""
    token = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(row_id) + r"(?![A-Za-z0-9_])")
    paths = [w for w in writes if isinstance(w, str)] if isinstance(writes, (list, tuple)) else []
    return any(token.search(n["note"]) or any(p in n["note"] for p in paths) for n in notes)


def _notes_for_row(notes: Sequence[dict], row_id: str, writes: object, raw_by_id: Mapping[str, Mapping]) -> list[dict]:
    """`notes` less each one that names another row (by id or write path) and not this row; a note naming no row is general and reaches every row."""
    out = []
    for n in notes:
        if _note_names_row([n], row_id, writes):
            out.append(n)
        elif not any(
            oid != row_id and _note_names_row([n], oid, (raw or {}).get("writes")) for oid, raw in raw_by_id.items()
        ):
            out.append(n)
    return out


def _revise_notes_block(notes: Sequence[dict], run_id: str) -> str:
    """The brief section listing each live note verbatim under its inherited id."""
    from coordinator_core.ops.dispatch_emit.op import _inherited_note_id

    lines = "\n".join(f"- {_inherited_note_id(n, run_id)}: {n['note']}" for n in notes)
    return f"## Revise notes (binding EM context)\n\n{lines}\n"


def _persisted_return_line(root: Path, kept_run: str, dep: str) -> str:
    """The brief line naming a kept dependency's persisted return; "" when the kept run holds none."""
    try:
        run_dir = record_dir(root, kept_run)
    except (OSError, ValueError):
        return ""
    if dep not in row_returns.read(run_dir, bounded=True):
        return ""
    where = row_returns.persisted_path(_rel(root, run_dir))
    return (
        f'Row {dep} is kept from run {kept_run}; its return is persisted at {where} under key "{dep}". '
        "Read it there; do not re-obtain it.\n"
    )


def _premise_row_ids(raw_by_id: dict) -> frozenset:
    """Rows another row names in an epistemic-premise `depends_on` edge. Their briefs carry the record
    line: a premise row that finishes without a verdict leaves its dependents unjudged (run 6467a3)."""
    ids = set()
    for raw in raw_by_id.values():
        edges = raw.get("depends_on") if isinstance(raw, dict) else None
        for edge in edges if isinstance(edges, list) else []:
            if isinstance(edge, dict) and edge.get("gate_kind") == EPISTEMIC_PREMISE and edge.get("chunk"):
                ids.add(edge["chunk"])
    return frozenset(ids)


def _kept_brief(kept_run: str) -> str:
    return f"Kept from run {kept_run}: this row's finished product and DONE report stand; no executor runs.\n"


def _prior_report_line(prior_rel: str) -> str:
    return (
        f"Prior run's report, set aside: {prior_rel}. It is the previous run's history, never this "
        "run's answer; this row re-executes against the current requirements."
    )


def _discharge_clauses_for(plan_text: str, root: Path, raw_rows: list) -> dict[str, str]:
    """Self-DR discharge clauses keyed by row id; {} without a readable `sizing_object`."""
    split = split_frontmatter(plan_text)
    cited = read_fm_field_unquoted(split.fm_text, "sizing_object") if split else None
    if not cited:
        return {}
    try:
        sizing = load_sizing(root, cited)
    except SizingFireRefused:
        return {}
    return discharge_clauses(raw_rows, sizing)


def _reviewer_brief(root: Path, run_dir: Path, row_id: str, raw: Mapping) -> str:
    """The blinded reviewer row's brief: exactly the falsifier-integrity phase's spec prompt for
    the plan the row's `falsifier_review_of` names, then the skill-weight headroom clause and the
    no-prose-pinning rule. Writes the can-report-red report the prompt cites under the run dir
    first. Trap: no intent block, plan context or plan text may be added -- any of them un-blinds
    the reviewer. Raises AskStageError, failing the whole
    stage, when the target's verdict is already cached."""
    target = raw.get("falsifier_review_of")
    if not isinstance(target, str) or not target.strip():
        raise AskStageError(f"reviewer row {row_id}: names no falsifier_review_of")
    if raw.get("writes") != []:
        raise AskStageError(f"reviewer row {row_id}: a reviewer is read-only, its writes must be []")
    reviewed = contained_path(root / target.strip(), [root])
    if reviewed is None or not reviewed.is_file():
        raise AskStageError(f"reviewer row {row_id}: falsifier_review_of {target!r} is not a plan under the repo")
    report_dir = Path(_rel(root, run_dir)) / "can-report-red"
    inputs = review_inputs([_rel(root, reviewed)], repo_root=root, report_dir=report_dir)
    if not inputs:
        raise AskStageError(f"reviewer row {row_id}: {target!r} carries no falsifier block")
    item = inputs[0]
    if item.cached is not None:
        raise AskStageError(f"reviewer row {row_id}: a cached verdict needs no reviewer dispatch")
    if item.report_path is not None:
        report = contained_path(root / item.report_path, [root])
        if report is None:
            raise AskStageError(f"reviewer row {row_id}: can-report-red path escapes the repo root")
        _write(report, item.report_json or "")
    # Deferred: ask_compose imports this module at load.
    from coordinator_core.ops.dispatch_emit.ask_compose import SKILL_WEIGHT_HEADROOM_CLAUSE

    return (
        f"{review_specs(inputs)[0].prompt}\n\n{SKILL_WEIGHT_HEADROOM_CLAUSE} "
        "As a reviewer, do not pin prose in tests: never add or demand a test asserting the wording "
        "of a skill, command or brief; assert a stable marker token instead."
    )


def _with_owner_roots(gated: Sequence[GatedRow]) -> list[GatedRow]:
    """Fill each gated row's ``owner_root`` from the machine-local registry, one lookup per
    distinct ``owner_repo``; ``""`` when unregistered. No process is spawned."""
    gated = list(gated)
    owners = {g.owner_repo for g in gated if g.owner_repo}
    if not owners:
        return gated
    from coordinator_core.machine_resolver import registry_get
    from coordinator_core.ops.fleet._memo_resolver import receiver_em_to_repo_key

    roots = {o: registry_get(receiver_em_to_repo_key(o)) or "" for o in owners}
    return [replace(g, owner_root=roots.get(g.owner_repo, "")) for g in gated]


def _engine_rows(
    root: Path,
    plan_path: Path,
    raw_by_id: Mapping[str, Mapping],
    gated: Sequence[GatedRow],
    run_sizing: Optional[Mapping],
    sibling_roots: Optional[Mapping[str, Path]] = None,
) -> tuple[dict, ...]:
    """Rows delivered in the engine plane, over the plan's ungated raw rows, the run sizing's
    register rows and the plan's evidence sidecar. One text scan and at most one resolver call."""
    from coordinator_core.ops.plan_tasks_mutate import evidence_sidecar_path

    withheld = {g.id for g in gated}
    plan_rows = [r for rid, r in raw_by_id.items() if rid not in withheld]
    register = ((run_sizing or {}).get("requirement_register") or {}).get("rows") or []
    sidecar = evidence_sidecar_path(plan_path)
    try:
        evidence = sidecar.read_text(encoding="utf-8") if sidecar.is_file() else ""
    except OSError:
        evidence = ""
    rows = engine_owner_rows(plan_rows, [r for r in register if isinstance(r, Mapping)], evidence, root)
    return tuple(rows) + _sibling_owner_rows(plan_rows, sibling_roots or {})


def _sibling_owner_rows(plan_rows: Sequence[Mapping], sibling_roots: Mapping[str, Path]) -> tuple[dict, ...]:
    """One owner-repo row (no ``engine`` flag) per staged plan row gated on a provisioned sibling,
    judged at that sibling's root."""
    out: list[dict] = []
    for raw in plan_rows:
        gates = raw.get("external_gate") if isinstance(raw, Mapping) else None
        for g in gates if isinstance(gates, list) else ():
            owner = g.get("owner_repo") if isinstance(g, Mapping) else None
            if owner in sibling_roots and g.get("cleared") is not True:
                out.append({"id": raw["id"], "owner_repo": owner, "owner_root": sibling_roots[owner].as_posix()})
                break
    return tuple(out)


def _only_rows(
    rows: list, exclusions: list, keep: frozenset, snap: Optional[resume_snapshot.Snapshot] = None,
    revise_ids: frozenset = frozenset(), pivot_resume: bool = False, kept: Optional[frozenset] = None,
    exact: bool = False,
) -> tuple[list, list, tuple[str, ...], list]:
    """The resume subset of a spine read, the resume rows a re-plan retired, and the dispatchable
    rows dropped as landed: `keep` rows plus the transitive closure of their open edge targets
    (a re-plan-added root a kept row depends on starts first), edges onto landed or closed rows
    stripped, and only `keep` rows among the owed/gated
    exclusions. With `snap` (the gate's snapshot), every known row outside `snap.not_to_run` is
    kept, rows a re-plan added included. A `keep` id the spine lacks but `snap.resume_rows` names
    is retired: reported, never staged, never refused. `revise_ids` (a ledger resume's register
    row ids) retire the same way, snapshot or not. With `pivot_resume` (a PIVOT-halted refire's
    from-scratch replan) with a snapshot, every missing id retires except one the snapshot records as
    landed or closed (`snap.not_to_run`), which refuses; without a snapshot no landed row is
    knowable, so a missing id refuses. Any other missing id refuses. With `kept` also given (a
    pivot leg's kept_rows, `frozenset()` when it kept none), every open unlanded id in
    `snap.resume_rows` outside `kept` retires even while the spine still holds it; a closed
    exclusion never does. With `exact`, the closure adds nothing: an open edge target outside
    `keep` refuses, naming it."""
    known = {r.id for r in rows} | {e.get("id") for e in exclusions}
    missing = keep - known
    retired: tuple[str, ...] = tuple(sorted(missing & revise_ids))
    missing = missing - revise_ids
    if snap is not None:
        retired = tuple(sorted({*retired, *(missing & snap.resume_rows)}))
        missing = missing - snap.resume_rows
    if pivot_resume and snap is not None and missing & snap.not_to_run:
        raise AskStageError(
            f"pivot replan deleted landed, closed or unstaged row(s): {sorted(missing & snap.not_to_run)}"
        )
    if pivot_resume and snap is not None and missing:
        retired = tuple(sorted({*retired, *missing}))
        missing = frozenset()
    if missing:
        raise AskStageError(f"resume row id(s) not in the plan's spine: {sorted(missing)}")
    superseded: frozenset = frozenset()
    if pivot_resume and snap is not None and kept is not None:
        closed = {e.get("id") for e in exclusions if _is_closed_exclusion(e)}
        superseded = frozenset((keep & snap.resume_rows & known) - kept - closed)
        retired = tuple(sorted({*retired, *superseded}))
    if snap is not None:
        keep = frozenset(known - snap.not_to_run - superseded)
    done = {
        *(snap.not_to_run if snap is not None else ()),
        *(e.get("id") for e in exclusions if _is_closed_exclusion(e)),
        *superseded,
    }
    by_id = {r.id: r for r in rows}
    frontier = [by_id[i] for i in keep if i in by_id]
    closure = set(keep)
    while frontier:
        row = frontier.pop()
        for e in row.depends_on:
            target = e.get("chunk") if isinstance(e, dict) else None
            if target is None or target in closure or target in done:
                continue
            if target not in known:
                raise AskStageError(
                    f"kept row {row.id}: depends_on {target!r} is neither kept nor evidenced done"
                    f" (not in the plan's spine or exclusions)"
                )
            if exact:
                raise AskStageError(
                    f"exact_rows: kept row {row.id} depends_on open row {target!r} outside the selection"
                )
            closure.add(target)
            if target in by_id:
                frontier.append(by_id[target])
    keep = frozenset(closure)
    kept_rows = []
    dropped = []
    for row in rows:
        if row.id not in keep:
            if row.id not in superseded:
                dropped.append(row)
            continue
        edges = [e for e in row.depends_on if not (isinstance(e, dict) and e.get("chunk") in done)]
        kept_rows.append(row._replace(depends_on=edges) if len(edges) != len(row.depends_on) else row)
    return kept_rows, [e for e in exclusions if e.get("id") in keep], retired, dropped


def _is_closed_exclusion(e: Mapping) -> bool:
    """A row the plan already counts done: landed by a checkpoint, closed by a `disposition`, or
    standing for another repo's work that repo already landed (`foreign-landed`)."""
    return e.get("reason") in ("checkpoint-landed", "disposition", FOREIGN_LANDED_REASON)


_DRAFT_STATUS = re.compile(r"^status:\s*['\"]?draft\b", re.MULTILINE)


def _draft_resume_without_evidence(
    plan_text: str, dropped: Sequence, snap: Optional[resume_snapshot.Snapshot]
) -> bool:
    """True when a resume subset emptied a never-staged (`status: draft`) plan and the gate recorded
    no reason for any row it dropped. A draft plan has no run history, so an unexplained drop is
    not evidence of landing; a dropped row with a recorded reason stays dropped."""
    if snap is None or not dropped:
        return False
    split = split_frontmatter(plan_text)
    if split is None or _DRAFT_STATUS.search(split.fm_text) is None:
        return False
    return not any(snap.reasons.get(r.id) for r in dropped)


def _resume_dropped_lines(
    full_rows: Sequence, full_exclusions: Sequence, rows: Sequence, exclusions: Sequence,
    snap: Optional[resume_snapshot.Snapshot],
) -> list[str]:
    """`<id> (<reason>)` for each spine row or exclusion the resume subset removed, so a zero-row
    refusal names rows the gate read as landed or closed."""
    kept = {r.id for r in rows} | {e.get("id") for e in exclusions}
    by_exclusion = {e.get("id"): e for e in full_exclusions}
    out: list[str] = []
    for rid in dict.fromkeys([*(r.id for r in full_rows), *by_exclusion]):
        if rid in kept:
            continue
        e = by_exclusion.get(rid) or {}
        reason = (snap.reasons.get(rid) if snap else None) or " ".join(
            str(x) for x in (e.get("reason"), e.get("detail")) if x
        ) or "outside only_rows"
        out.append(f"{rid} ({reason})")
    return out


def _drop_reminted_em_rows(plan_path: Path, raw_by_id: Mapping[str, Mapping], keep: frozenset) -> tuple[str, ...]:
    """Ids of a ledger re-plan's em-performed rows whose register rows an em-discharged
    em-performed row already serves; the caller omits them. A row with no register_rows, itself
    discharged, or chained to a discharged row is never returned."""
    from coordinator_core.ops.dispatch_emit.em_only_act import row_is_em_performed
    from coordinator_core.ops.plan_tasks_mutate import read_em_discharges

    discharged = read_em_discharges(plan_path)
    if not discharged:
        return ()
    served: set[str] = set()
    for row_id in discharged:
        raw = raw_by_id.get(str(row_id))
        if raw is not None and row_is_em_performed(raw):
            served.update(str(x) for x in raw.get("register_rows") or ())
    dupes = []
    for row_id in sorted(keep):
        raw = raw_by_id.get(row_id)
        if raw is None or row_id in discharged or not row_is_em_performed(raw):
            continue
        regs = {str(x) for x in raw.get("register_rows") or ()}
        if regs and regs <= served and not _reaches(raw_by_id, row_id, discharged):
            dupes.append(row_id)
    return tuple(dupes)


def _reaches(raw_by_id: Mapping[str, Mapping], start: str, targets) -> bool:
    """True when `start`'s transitive depends_on chunk edges reach any id in `targets`."""
    seen: set[str] = set()
    stack = [start]
    while stack:
        raw = raw_by_id.get(stack.pop())
        for edge in (raw or {}).get("depends_on") or ():
            chunk = edge.get("chunk") if isinstance(edge, Mapping) else edge
            if not isinstance(chunk, str) or chunk in seen:
                continue
            if chunk in targets:
                return True
            seen.add(chunk)
            stack.append(chunk)
    return False


_UNKNOWN_RECEIVER_MARK = "UNKNOWN RECEIVER"
_AMBIGUOUS_RECEIVER_MARK = "is ambiguous among live peers"


def _unknown_receiver_detail(to: str) -> str:
    return (
        f"receiver {to!r} is unknown to the registry, memo.draft refuses it as {_UNKNOWN_RECEIVER_MARK}; "
        "post it as a PR/issue comment and close the row with delivered_via other and an http(s) "
        "disposition_ref"
    )


def _demote_unregistered_memo_rows(
    rows: list,
    owed: list,
    raw_by_id: Mapping[str, Mapping],
    classify_receiver: Optional[Callable[[str, bool], object]] = None,
) -> tuple[list, list]:
    """Rows that stay dispatchable, and `owed` plus every memo-send row whose receiver the registry
    refuses and every row transitively behind one. One classification per memo row."""
    from coordinator_core.ops.dispatch_emit.memo_rows import memo_receiver_resolution

    root_to: dict[str, str] = {}
    root_detail: dict[str, str] = {}
    for row in rows:
        fields = getattr(row, "memo_send", None)
        to = fields.get("to") if isinstance(fields, Mapping) else None
        if not to:
            continue
        state, matches = memo_receiver_resolution(to, classify_receiver)
        if state in ("unknown", "ambiguous"):
            root_to[row.id] = to
            if state == "ambiguous":
                root_detail[row.id] = (
                    f"receiver {to!r} {_AMBIGUOUS_RECEIVER_MARK}: {', '.join(matches)}; "
                    "name one in memo_to"
                )
    if not root_to:
        return rows, owed

    def _preds(row) -> list[str]:
        return [e.get("chunk") if isinstance(e, Mapping) else e for e in row.depends_on]

    root_of: dict[str, str] = dict(zip(root_to, root_to))
    changed = True
    while changed:
        changed = False
        for row in rows:
            if row.id in root_of:
                continue
            for pred in _preds(row):
                if pred in root_of:
                    root_of[row.id] = root_of[pred]
                    changed = True
                    break
    new_owed = list(owed)
    for row in rows:
        root = root_of.get(row.id)
        if root is None:
            continue
        if row.id == root:
            new_owed.append(
                OwedRow(
                    id=row.id,
                    reason="memo-send",
                    detail=root_detail.get(root) or _unknown_receiver_detail(root_to[root]),
                )
            )
        else:
            new_owed.append(
                OwedRow(
                    id=row.id,
                    reason="withheld_by_owed_dependency",
                    detail=f"behind memo-send row {root}, whose receiver {root_to[root]!r} the registry refuses",
                )
            )
    return [r for r in rows if r.id not in root_of], new_owed


#: `OwedRow.reason` of a code-edit row whose `writes` is still UNDECLARED once the stage reads the spine: the
#: script re-plans its writes in the run (`ask_compose.WRITES_REPLAN_REASON` is the same literal) instead of spawning it.
WRITES_UNDECLARED_AT_DISPATCH = "writes-undeclared-at-dispatch"

_WRITES_REPLAN_KINDS = frozenset({"code-edit"})


def _route_undeclared_writes(rows: list, owed: list) -> tuple[list, list, tuple[str, ...]]:
    """`(rows, owed, replan_ids)`: every code-edit row whose writes is UNDECLARED and which no open row still
    gates by an epistemic-premise edge moves to `owed` as `writes-undeclared-at-dispatch`, and each row
    transitively behind one moves with it as `withheld_by_owed_dependency`. An UNDECLARED row held by a
    premise row still in `rows` stays: `build_waves` holds it until that premise lands."""
    from coordinator_core.ops.dispatch_emit.spine_read import UNDECLARED

    open_ids = {r.id for r in rows}
    roots: dict[str, str] = {}
    for row in rows:
        if row.writes is not UNDECLARED or getattr(row, "change_kind", None) not in _WRITES_REPLAN_KINDS:
            continue
        if row.writes_under:
            continue
        gates = [
            e.get("chunk")
            for e in row.depends_on
            if isinstance(e, Mapping) and e.get("gate_kind") == "epistemic-premise"
        ]
        open_gates = [g for g in gates if g in open_ids]
        if open_gates:
            continue
        roots[row.id] = (
            "its premise row(s) " + ", ".join(str(g) for g in gates) + " are finished and recorded no writes for it"
            if gates
            else "it declares no writes and no premise row derives them"
        )
    if not roots:
        return rows, owed, ()
    preds = _predecessors(list(rows))
    behind: dict[str, str] = dict(zip(roots, roots))
    changed = True
    while changed:
        changed = False
        for row in rows:
            if row.id in behind:
                continue
            hit = next((p for p in sorted(preds.get(row.id, ())) if p in behind), None)
            if hit is not None:
                behind[row.id] = behind[hit]
                changed = True
    new_owed = list(owed)
    for row in rows:
        root = behind.get(row.id)
        if root is None:
            continue
        if row.id == root:
            new_owed.append(OwedRow(id=row.id, reason=WRITES_UNDECLARED_AT_DISPATCH, detail=roots[root]))
        else:
            new_owed.append(
                OwedRow(
                    id=row.id,
                    reason="withheld_by_owed_dependency",
                    detail=f"behind row {root}, whose writes are undeclared at dispatch",
                )
            )
    return [r for r in rows if r.id not in behind], new_owed, tuple(roots)


#: `OwedRow.reason` of a row `workflow.revise park_rows` holds out of dispatch; it stays open for a later unpark.
PARKED_ROW_REASON = "parked"


def _route_parked_rows(rows: list, owed: list, parked: Mapping[str, str]) -> tuple[list, list]:
    """`(rows, owed)`: each staged row in `parked` (`{row id: reason}`) moves to `owed` as `parked`, and each
    row transitively behind one (`wave_map.transitive_dependents`, the edges `dispatch.emit` holds) moves with
    it as `withheld_by_owed_dependency`. A parked id not among `rows` is ignored; no row is dropped."""
    roots = {r.id for r in rows if r.id in parked}
    if not roots:
        return rows, owed
    behind = transitive_dependents(list(rows), set(roots))
    new_owed = list(owed)
    for row in rows:
        if row.id in roots:
            new_owed.append(OwedRow(id=row.id, reason=PARKED_ROW_REASON, detail=parked[row.id]))
        elif row.id in behind:
            new_owed.append(
                OwedRow(
                    id=row.id,
                    reason="withheld_by_owed_dependency",
                    detail=f"behind parked row(s) {', '.join(behind[row.id])}",
                )
            )
    return [r for r in rows if r.id not in roots and r.id not in behind], new_owed


def _parked_chain(root: Path, run_id: str) -> dict[str, str]:
    """`{row: reason}` parked on `run_id`'s `resumed_from` chain; empty when none or unreadable."""
    from coordinator_core.ops.dispatch_emit import run_park_rows

    try:
        return run_park_rows.read_chain(root, run_id)
    except (OSError, ValueError, KeyError):
        return {}


def _recorded_stages_parked_row(record: Path, root: Path, run_id: str) -> bool:
    """True when the recorded manifest still stages a row parked since, so an `already_staged` reply would
    launch it; the caller restages instead."""
    parked = _parked_chain(root, run_id)
    manifest = _recorded_manifest(record) if parked else None
    return manifest is not None and any(
        isinstance(r, Mapping) and str(r.get("id")) in parked for r in manifest.get("rows") or ()
    )


def _declared_delete_brief_clause(run_id: str, row_id: str, writes: Sequence[str]) -> str:
    """The declared-delete marker clause for one executor brief; empty while the channel is dormant
    or when every declared write is under scratch/. Every executor brief route appends this."""
    from coordinator_core.bash_guards import _declared_delete_license
    from coordinator_core.bash_guards import block_subagent_destructive_action as guard

    if not guard._DECLARED_DELETE_CHANNEL_LIVE:
        return ""
    if not isinstance(writes, (list, tuple)):
        return ""
    if all(str(w).replace("\\", "/").startswith("scratch/") for w in writes):
        return ""
    return _declared_delete_license.brief_clause(run_id, row_id)


def memo_draft_brief_text(
    *, subject: str, slug: str, to: str, kind: str, title: str, draft_rel: str, body: str
) -> str:
    """The executor brief that stages one outbox draft with `cross-repo-memo draft` and fills its body.

    Shared by the stage-time memo-draft step and the composed script's cross-repo route leg. The
    brief never sends: the EM sends."""
    return (
        f"Stage the outbox draft for {subject}. Run, from the repo root:\n\n"
        f"    cross-repo-memo draft {slug} --to {shlex.quote(to)} --kind {kind} "
        f"--title {shlex.quote(title)}\n\n"
        f"Then Edit the memo body in {draft_rel} to carry the row's content below. Never run "
        "`cross-repo-memo send`: the EM sends. Touch no other file.\n\n"
        f"Row body:\n\n{body}\n"
    )


def _memo_draft_steps(
    root: Path,
    run_dir: Path,
    owed: Sequence[OwedRow],
    raw_by_id: Mapping[str, Mapping],
    intent: str,
    staged: Sequence[ManifestRow] = (),
    classify_receiver: Optional[Callable[[str, bool], object]] = None,
) -> tuple[list[OwedRow], list[ManifestRow]]:
    """Does the outbox hold the draft each owed `memo-send` row's send needs? One dispatched draft
    step per row whose draft is absent and whose receiver is named; the row stays owed for the EM's
    send either way, its detail saying why no step was staged. It stages a draft for a row the EM
    still sends: `performer: em`, or a receiver the registry refuses.

    The step inherits the owed row's `depends_on` edges that name a `staged` row, and sits one wave
    after the latest of them: the draft carries content those rows produce."""
    from coordinator_core.ops.dispatch_emit.memo_rows import memo_receiver_unregistered
    from coordinator_core.ops.dispatch_emit.spine_read import memo_draft_fields
    from coordinator_core.session.machinery_paths import LEGACY_MEMO_OUTBOX_RELDIR, MEMO_OUTBOX_RELDIR

    out_owed: list[OwedRow] = []
    steps: list[ManifestRow] = []
    for o in owed:
        if o.reason != "memo-send" or _UNKNOWN_RECEIVER_MARK in o.detail or _AMBIGUOUS_RECEIVER_MARK in o.detail:
            out_owed.append(o)
            continue
        raw = raw_by_id.get(o.id) or {}
        fields, why = memo_draft_fields(dict(raw))
        if fields is None:
            out_owed.append(replace(o, detail=f"{o.detail} (no draft step staged: {why})"))
            continue
        if memo_receiver_unregistered(fields["to"], classify_receiver):
            out_owed.append(
                replace(
                    o,
                    detail=f"{o.detail} (no draft step staged: {_unknown_receiver_detail(fields['to'])})",
                )
            )
            continue
        slug = fields["slug"]
        draft_rel = f"{MEMO_OUTBOX_RELDIR}/{slug}.md"
        if (root / draft_rel).is_file() or (root / LEGACY_MEMO_OUTBOX_RELDIR / f"{slug}.md").is_file():
            out_owed.append(o)
            continue
        deps, wave = _staged_dependencies(raw, staged)
        step_id = f"{o.id}-memo-draft"
        brief = run_dir / "briefs" / f"{step_id}.md"
        body = raw.get("brief") or raw.get("body") or ""
        text = memo_draft_brief_text(
            subject=f"memo-send row {o.id}", slug=slug, to=fields["to"], kind=fields["kind"],
            title=fields["title"], draft_rel=draft_rel, body=body,
        )
        delete_clause = _declared_delete_brief_clause(run_dir.name, step_id, (draft_rel,))
        if delete_clause:
            text = text.rstrip() + "\n\n" + delete_clause + "\n"
        _write(brief, (intent + "\n" + text) if intent else text)
        steps.append(
            ManifestRow(
                id=step_id,
                agent_type=_EXECUTOR_AGENT_TYPE,
                model=resolve_agent_model(_EXECUTOR_AGENT_TYPE, None),
                brief_path=_rel(root, brief),
                writes=(draft_rel,),
                wave=wave,
                deps=deps,
            )
        )
        out_owed.append(o)
    return out_owed, steps


def _route_source(
    row_id: str, routes: Mapping, raw_by_id: Mapping[str, Mapping], family_taken: bool = False
) -> str:
    """`route-table` for a class-routed row, `overlay` when the raw plan row names an agent_type, else `default`.

    Reads the raw row: `route_rows` rewrites the parsed row's agent_type, so it cannot show explicitness.
    A row a sizing family took is `default`: its default-executor pin was not an overlay.
    """
    if row_id in routes:
        return "route-table"
    if family_taken:
        return "default"
    return "overlay" if (raw_by_id.get(row_id) or {}).get("agent_type") else "default"


def _report_interpreter_pin_defect(root: Path, report: dict, target_roots: Iterable[str] = ()) -> None:
    """Advisory: a declared `targeted_test_python` that does not resolve on this host is added to `report`
    as `interpreter_pin_defect` (defect text plus remedy) and a `warnings` entry. Each distinct target repo
    root in `target_roots` (other than `root`) is resolved too; its defect lands under `interpreter_pin_defects`
    (root -> text) and a `warnings` entry naming that root. The stage proceeds (recoverable work is never
    denied); key resolution only, no process. Never raises."""
    from coordinator_core.ops.dispatch_emit import interpreter_pin

    def _defect(repo: str) -> Optional[tuple[str, str]]:
        try:
            pin = interpreter_pin.resolve_targeted_test_python(repo)
        except Exception:  # noqa: BLE001 -- a preflight advisory must not fail the stage
            return None
        if not pin.defect:
            return None
        return pin.command or "", f"{pin.defect}; {interpreter_pin.remedy_for(repo)}"

    own = _defect(str(root))
    if own:
        command, text = own
        report["interpreter_pin_defect"] = text
        report["warnings"] = [
            *report.get("warnings", ()),
            f"{interpreter_pin.DEFECT_PREFIX} targeted_test_python `{command}`: {text}; "
            "clean-overlay verify cannot run under it",
        ]
    seen = {os.path.normcase(os.path.abspath(str(root)))}
    for target in target_roots:
        key = os.path.normcase(os.path.abspath(str(target))) if target else ""
        if not key or key in seen:
            continue
        seen.add(key)
        hit = _defect(str(target))
        if not hit:
            continue
        command, text = hit
        report["interpreter_pin_defects"] = {**report.get("interpreter_pin_defects", {}), str(target): text}
        report["warnings"] = [
            *report.get("warnings", ()),
            f"{interpreter_pin.DEFECT_PREFIX} target repo {target} targeted_test_python `{command}`: {text}; "
            "clean-overlay verify there cannot run under it",
        ]


def _family_routing_report(sizing_family: str, row_families: Mapping[str, str]) -> dict:
    """`family_routes` (row id -> non-claude family) and, when the sizing names a non-claude family
    that no row took, a `warnings` entry. Empty when nothing is routed and no family is named."""
    out: dict = {}
    routed = {rid: fam for rid, fam in row_families.items() if fam != "claude"}
    if routed:
        out["family_routes"] = routed
    if sizing_family != "claude" and sizing_family not in routed.values():
        out["warnings"] = [
            f"sizing family {sizing_family!r} reached no row: no executor row was free to take it "
            "(none, pinned to another agent_type, or already routed); all rows run on claude"
        ]
    return out


def _unbound_family_refusal(
    sizing_rel: Optional[str], sizing_family: str, row_families: Mapping[str, str], inherited: bool
) -> Optional[str]:
    """Refusal text when the sizing's own top-level non-claude `family` is bound by no row; None otherwise.
    An inherited family (`inherited`) keeps the routing report's warning."""
    if inherited or sizing_family == "claude" or sizing_family in row_families.values():
        return None
    return (
        f"sizing {sizing_rel or ''} family {sizing_family!r} reached no row: no executor row was free to take it "
        "(none, pinned to another agent_type, or already routed). Free a write row or drop `family`."
    )


def _staged_dependencies(raw: Mapping, staged: Sequence[ManifestRow]) -> tuple[tuple[str, ...], int]:
    """The ids `raw.depends_on` names among `staged`, and the wave one past the latest of them (0 for none)."""
    waves = {r.id: r.wave for r in staged}
    ids: list[str] = []
    for edge in raw.get("depends_on") or ():
        chunk = edge.get("chunk") if isinstance(edge, Mapping) else edge
        if isinstance(chunk, str) and chunk in waves and chunk not in ids:
            ids.append(chunk)
    return tuple(ids), (max(waves[i] for i in ids) + 1 if ids else 0)


def _one_module_group(rows: Sequence[ManifestRow], raw_by_id: Mapping[str, Mapping]) -> tuple[str, ...]:
    """Ids of the executor rows one agent takes when their writes jointly are one module and its tests, else ().

    Reviewer, family, kept and `needs_slot` rows stay out. Empty too when the members differ in
    agent_type, model or effort, fewer than two qualify, or a row outside the group sits between two
    members in the dependency chain (the shared agent would run a member before its dependency)."""
    members = [
        r
        for r in rows
        if not (
            r.agent_type == REVIEWER_AGENT_TYPE
            or r.family
            or r.kept_from
            or (raw_by_id.get(r.id) or {}).get("needs_slot") is True
        )
    ]
    if len(members) < 2 or len({(r.agent_type, r.model, r.effort or "") for r in members}) != 1:
        return ()
    if not one_module_footprint([w for r in members for w in r.writes]):
        return ()
    ids = {r.id for r in members}
    deps_of = {r.id: set(r.deps) for r in rows}
    for r in members:
        stack, seen = [d for d in deps_of[r.id] if d not in ids], set()
        while stack:
            d = stack.pop()
            if d in seen:
                continue
            seen.add(d)
            if deps_of.get(d, set()) & ids:
                return ()
            stack.extend(x for x in deps_of.get(d, ()) if x not in ids)
    return tuple(r.id for r in members)


def _group_rows(
    rows: Sequence[ManifestRow], sizes: Mapping[str, int], raw_by_id: Mapping[str, Mapping]
) -> tuple[list[ManifestRow], tuple[tuple[str, ...], ...]]:
    """Rows with `group` set where small same-wave rows share one agent, and every agent's member
    ids in proposal order (solo rows included). Reviewer and `needs_slot` rows get a unique key so
    they stay solo; a one-member group leaves `group` empty. Row order is unchanged.

    Every ask brief carries the same fixed prompt, so a row's size is its distance past the smallest
    brief plus `ASK_BRIEF_BASE_BYTES`; the raw size (~15.9k) would put every row past the group caps."""
    one_agent = _one_module_group(rows, raw_by_id)
    if one_agent:
        rest = tuple((r.id,) for r in rows if r.id not in one_agent)
        wave_of = {r.id: r.wave for r in rows}
        gid = f"g{wave_of[one_agent[0]]}-{one_agent[0]}"
        return [replace(r, group=gid if r.id in one_agent else "") for r in rows], (one_agent, *rest)
    floor = min(sizes.values(), default=0)
    sizes = {k: v - floor + ASK_BRIEF_BASE_BYTES for k, v in sizes.items()}
    units = []
    for r in rows:
        solo = r.agent_type == REVIEWER_AGENT_TYPE or r.family or (raw_by_id.get(r.id) or {}).get("needs_slot") is True
        key = f"solo:{r.id}" if solo else f"{r.wave}|{','.join(sorted(r.deps))}|{r.agent_type}|{r.model}|{r.effort or ''}"
        units.append(Unit(r.id, key, sizes.get(r.id, 0)))
    groups = propose_groups(sorted(units, key=lambda u: u.key), per_agent=ASK_UNITS_PER_AGENT)
    wave_of: dict[str, int] = {}
    for r in rows:
        wave_of.setdefault(r.id, r.wave)
    group_of = {m: f"g{wave_of[g[0]]}-{g[0]}" for g in groups if len(g) > 1 for m in g}
    return [replace(r, group=group_of.get(r.id, "")) for r in rows], groups


def _refuse_unapproved_design(sizing: Mapping, sizing_rel: str) -> None:
    """Refuse staging under a canvas design_route the PM has not approved."""
    payload, error = design_route.read(sizing, sizing_rel)
    if error:
        raise AskStageError(error)
    refusal = design_route.stage_refusal(payload)
    if refusal:
        raise AskStageError(refusal)


_FLAT_PLAN_EDGE = re.compile(r"^(docs/plans/)((\d{4}-\d{2})-\d{2}-[^/]+)$")


def _plan_edge_layouts(edge: str) -> list[str]:
    """`edge` plus its collapsed-date, flat and sharded (`docs/plans/YYYY-MM/`) layout twins, in probe order."""
    from coordinator_core.ops.dispatch_emit.sizing_fire import flat_plan_edge, single_dated_plan_edge

    out: list[str] = []
    for cand in (edge, single_dated_plan_edge(edge)):
        for twin in (cand, flat_plan_edge(cand)):
            m = _FLAT_PLAN_EDGE.match(twin)
            for path in (twin, f"{m.group(1)}{m.group(3)}/{m.group(2)}" if m else None):
                if path and path not in out:
                    out.append(path)
    return out


def _sizing_plan_edge(root: Path, sizing_rel: str) -> Optional[str]:
    """The sizing's `plan:` edge resolved to an existing plan file, in whichever layout (flat or sharded) holds it.

    Raises AskStageError `PLAN-EDGE-DANGLING` when the edge exists in no layout. Returns None for an
    unloadable sizing, an edge-less sizing, or an edge escaping the repo (left to the sizing_path arm)."""
    sizing = _run_sizing(root, sizing_rel)
    edge = sizing.get("plan") if sizing else None
    if not isinstance(edge, str) or not edge.strip():
        return None
    edge = edge.strip()
    if contained_path(root / edge, [root]) is None:
        return None
    for cand in _plan_edge_layouts(edge):
        found = contained_path(root / cand, [root])
        if found is not None and found.is_file():
            return cand
    raise AskStageError(f"PLAN-EDGE-DANGLING: {sizing_rel} has plan edge {edge!r}, but that file exists in no layout")


def _sizing_file(root: Path, rel: str | None) -> str | None:
    """`rel` when it is a file inside `root`, else None."""
    if not isinstance(rel, str) or not rel.strip():
        return None
    rel = rel.strip().replace(chr(92), "/")
    found = contained_path(root / rel, [root])
    if found is None or not found.is_file():
        return None
    return rel


def _recorded_sizing_rel(root: Path, run_id: str) -> str | None:
    """The sizing path on this run's `run.json`, when that file exists.

    A stage reader can rename both the plan and the sizing in the command it
    copies. The run record still names the sizing that was submitted.
    """
    try:
        record = record_dir(root, run_id)
    except ValueError:
        return None
    path = record / "run.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    rel = data.get("sizing_rel") if isinstance(data, dict) else None
    return _sizing_file(root, rel if isinstance(rel, str) else None)


def _sizing_named_plan(root: Path, plan_rel: str, sizing_rel: str) -> str:
    """The plan path to stage when the caller path and the sizing-named path disagree.

    An existing caller path with a different file name is that plan. A missing caller
    path uses the sizing-named file when that file exists, including when the names
    differ. Same file name, different directory: the sizing-named file when it exists,
    else the caller path where the plan was written. Neither file: `PLAN-PATH-MISMATCH`.
    Trap: refusing an existing `plan_rel` denies recoverable work, an engine bug, never a guard.
    """
    from coordinator_core.ops.dispatch_emit.sizing_fire import s_plan_path

    named = s_plan_path(sizing_rel)
    given = plan_rel.replace(chr(92), "/")
    named_path = contained_path(root / named, [root])
    given_path = contained_path(root / given, [root])
    named_exists = named_path is not None and named_path.is_file()
    given_exists = given_path is not None and given_path.is_file()
    same_name = PurePosixPath(given).name == PurePosixPath(named).name
    if given == named or (given_exists and not same_name):
        return plan_rel
    if named_exists:
        return named
    if given_exists:
        return plan_rel
    raise AskStageError(
        f"PLAN-PATH-MISMATCH: plan_path {given!r} is not the sizing-named {named!r}, and neither file exists"
    )


def _refuse_misrouted_xs_mint(sizing: Mapping, sizing_rel: str, writes: Sequence[str]) -> None:
    """Raise AskStageError `XS-MINT-MISROUTED` for a sizing the XS mint must not take: one with a
    `plan:` edge or a non-XS `estimate.tshirt`; `XS-MINT-NO-WRITES` for an empty `writes`.

    A sizing with no readable tshirt is left to the writes check (the mint itself needs no estimate)."""
    edge = sizing.get("plan")
    has_edge = isinstance(edge, str) and bool(edge.strip())
    try:
        arm = resolve_arm(sizing)
    except SizingFireRefused:
        arm = ARM_XS
    if has_edge or arm != ARM_XS:
        why = f"plan edge {edge!r}" if has_edge else f"arm {arm!r}"
        raise AskStageError(
            f"XS-MINT-MISROUTED: {sizing_rel} has {why}; stage it by plan_path, not sizing_path"
        )
    if not any(str(w).strip() for w in writes):
        raise AskStageError(f"XS-MINT-NO-WRITES: {sizing_rel} is an XS arm and needs at least one writes path")


def _recorded_xs_writes(root: Path, record: Path, prior: str) -> list[str]:
    """The `writes` of every row in the halted predecessor's recorded manifest (else this run's own), in order; [] when none is readable.

    A refire of an XS sizing names no writes: the footprint it minted is in the run record."""
    records = [record_dir(root, prior)] if prior else []
    records.append(record)
    for rec in records:
        manifest = _recorded_manifest(rec)
        paths = [
            w for row in (manifest or {}).get("rows") or () if isinstance(row, Mapping)
            for w in row.get("writes") or () if isinstance(w, str) and w.strip()
        ]
        if paths:
            return list(dict.fromkeys(paths))
    return []


MERGE_WRITES_UNRESOLVED = "MERGE-WRITES-UNRESOLVED"
MERGE_WRITES_EMPTY = "MERGE-WRITES-EMPTY"
MERGE_WRITES_HELD = "MERGE-WRITES-HELD"
MERGE_HELD_REASON = "holds an uncommitted edit this session did not make"
MERGE_HELD_KEY = "merge_held_writes"
_MERGE_SENTENCE = re.compile(r"\bmerg(?:e|es|ed|ing)\b", re.IGNORECASE)
_MERGE_NEGATED = re.compile(
    r"\b(?:do not|don't|dont|never|must not)\s+(?:[\w\-]+\s+){0,2}?merg(?:e|es|ed|ing)\b|\bwithout\s+merging\b",
    re.IGNORECASE,
)
_CHANGE_VERB = re.compile(
    r"\b(?:implement|refactor|port|bump|drop|adjust|adapt|extend|move|revert|resolve|clean|make|build|repair|correct"
    r"|improve|convert|switch|then|also)\b",
    re.IGNORECASE,
)
_FORBID = r"(?:do not|don't|dont|never|must not|without)\b"
_PIECE_CUT = re.compile(rf"[,;:.!?\n]|\b(?:and|but|then|so)\b|(?=\b{_FORBID})", re.IGNORECASE)
_FORBID_HEAD = re.compile(_FORBID, re.IGNORECASE)
_INTO_TARGET = re.compile(
    r"\b(?:into|onto)\s+(?:(?:the|our|my)\s+)?(?:(?:local|current)\s+)?`?[\w./\-]+`?(?:\s+branch\b)?", re.IGNORECASE
)
_PIECE_WORD = re.compile(r"[\w'/\-]+")
_MERGE_WORDS = frozenset("please merge the our my local remote branch branches named called".split())
_PUSH_WORDS = frozenset("push it the branch result to origin".split())
_FORBID_WORDS = _PUSH_WORDS | frozenset(
    "pushing publish publishing force squash squashing rebase rebasing conflict conflicts anything any other else"
    " delete deleting change changes changing edit edits touch file files".split()
)
_BRANCH_WORD = re.compile(r"\bbranch(?:es)?\b", re.IGNORECASE)
_BRANCH_REF = re.compile(r"`([\w][\w./@{}^~\-]*)`|\bbranch\s+['\"]?([\w][\w./\-]*)", re.IGNORECASE)
_MERGE_TARGET = re.compile(r"\b(?:into|onto)\s+(?:(?:the|our|my)\s+)?(?:(?:local|current)\s+)?$", re.IGNORECASE)
_NOT_A_REF = frozenset({"branch", "named", "called", "the", "into", "from", "with", "and", "to", "a", "of"})


def _local_merge_refs(sizing: Mapping) -> Optional[list[str]]:
    """trap: lexical. None means no merge ask; [] means a merge ask naming no branch."""
    refs: list[str] = []
    merge_ask = False
    for sentence in re.split(r"(?<=[.!?])\s+|\n", str(sizing.get("intent") or "")):
        if not (_MERGE_SENTENCE.search(sentence) and _BRANCH_WORD.search(sentence)):
            continue
        if _MERGE_NEGATED.search(sentence) or is_conditional(sentence):
            continue
        merge_ask = True
        for m in _BRANCH_REF.finditer(sentence):
            if _MERGE_TARGET.search(sentence[: m.start()]):
                continue
            ref = (m.group(1) or m.group(2) or "").rstrip(".,;:)")
            if ref and ref.lower() not in _NOT_A_REF and ref not in refs:
                refs.append(ref)
    return refs if merge_ask else None


def _only_merge_words(piece: str) -> bool:
    forbid = _FORBID_HEAD.match(piece)
    if forbid:
        piece, known = piece[forbid.end():], _FORBID_WORDS
    elif re.match(r"push\b", piece, re.IGNORECASE):
        known = _PUSH_WORDS
    else:
        piece, known = _INTO_TARGET.sub(" ", piece), _MERGE_WORDS
    return known.issuperset(_PIECE_WORD.findall(piece.lower()))


def _pure_merge(root: Path, sizing: Mapping) -> bool:
    """True when the ask is nothing but the merge of a branch with unmerged commits.

    trap: lexical, so any word it does not know says False: a missed pure merge costs a needless test, a wrong
    True loses a needed one. Read from the sizing and not from how `writes` was filled: a refire takes them
    from the record."""
    from coordinator_core.ops.dispatch_emit.sizing_xs_mint import _EDIT_VERB

    refs = _local_merge_refs(sizing)
    if not refs:
        return False

    def plain(text: str) -> str:
        return _BRANCH_REF.sub(
            lambda m: " branch " if (m.group(1) or m.group(2)).rstrip(".,;:)") in refs else m.group(0), text
        )

    criterion = sizing.get("exit_criterion")
    statement = plain(str(criterion.get("statement") or "") if isinstance(criterion, Mapping) else "")
    if _EDIT_VERB.search(statement) or _CHANGE_VERB.search(statement):
        return False
    pieces = _PIECE_CUT.split(plain(str(sizing.get("intent") or "")))
    return all(_only_merge_words(p.strip()) for p in pieces) and bool(_merged_paths(root, refs))


def _merged_paths(root: Path, refs: Sequence[str]) -> list[str]:
    """invariant: two git spawns whatever the ref count (amplification gate); renames list both paths."""
    from coordinator_core.git.run import run_git

    wanted = [r for r in refs if not r.startswith("-")]
    if not wanted:
        return []
    batch = "".join(f"{r}^{{commit}}\n" for r in wanted).encode("utf-8")
    resolved = run_git(["cat-file", "--batch-check"], cwd=str(root), input=batch)
    if not resolved.ok:
        return []
    shas = [f[0] for f in (line.split() for line in resolved.stdout.splitlines()) if len(f) == 3 and f[1] == "commit"]
    if not shas:
        return []
    log = run_git(
        ["log", "-c", "--no-renames", "--format=", "--name-only", "-z", *shas, "--not", "HEAD", "--"],
        cwd=str(root), binary=True,
    )
    if not log.ok:
        return []
    names = (p.lstrip("\n") for p in log.stdout_bytes.decode("utf-8", "replace").split("\0"))
    return list(dict.fromkeys(p for p in names if p))


def _held_in(manifest: Optional[Mapping]) -> list[str]:
    """The merged paths a staged manifest dict records as held."""
    return [
        d["path"] for d in (manifest or {}).get("dropped_writes") or ()
        if isinstance(d, Mapping) and d.get("sentence") == MERGE_HELD_REASON
    ]


def _foreign_uncommitted(root: Path, paths: Sequence[str], session_id: Optional[str]) -> list[str]:
    """invariant: fails closed -- no session id owns nothing, and an unreadable status raises."""
    from coordinator_core.git.run import run_git
    from coordinator_core.ops.dispatch_emit import session_adopt

    status = run_git(
        ["status", "--porcelain", "-z", "--no-renames", "--untracked-files=all"], cwd=str(root), binary=True,
    )
    if not status.ok:
        raise AskStageError(f"{MERGE_WRITES_HELD}: git status failed, so uncommitted edits cannot be ruled out")
    entries = status.stdout_bytes.decode("utf-8", "replace").split("\0")
    dirty = {e[3:] for e in entries if len(e) > 3}
    touched = [p for p in paths if p in dirty]
    own = set(session_adopt.session_owned(root, session_id, touched))
    return [p for p in touched if p not in own]


def _merge_ask_writes(
    root: Path, sizing: Mapping, sizing_rel: str, session_id: Optional[str],
) -> Optional[tuple[list[str], list[str]]]:
    """invariant: None means no merge ask; a merge ask returns `(non-empty writes, held)` or raises."""
    refs = _local_merge_refs(sizing)
    if refs is None:
        return None
    paths = _merged_paths(root, refs)
    if not paths:
        named = ", ".join(refs) or "no branch named"
        raise AskStageError(
            f"{MERGE_WRITES_UNRESOLVED}: {sizing_rel} asks for a local branch merge ({named}) "
            "but no merged path resolves against HEAD; name an existing local branch or declare writes"
        )
    held = _foreign_uncommitted(root, paths, session_id)
    writes = [p for p in paths if p not in held]
    if not writes:
        raise AskStageError(
            f"{MERGE_WRITES_HELD}: every merged path holds an uncommitted edit this session did not make "
            f"({', '.join(held)}); land or wait out those edits, then re-fire"
        )
    return writes, held


def _refuse_empty_merge_rows(
    root: Path, sizing: Optional[Mapping], sizing_rel: Optional[str], rows: Sequence[ManifestRow],
) -> None:
    """trap: only an all-empty executor scope is refused; any writing row, or only reviewer rows, passes. So does an
    ask whose named refs resolve to no unmerged commit: "merge the duplicate branches of an if" is no git merge."""
    if not sizing or not sizing_rel:
        return
    executors = [r for r in rows if r.agent_type != REVIEWER_AGENT_TYPE]
    if not executors or any(r.writes for r in executors):
        return
    paths = _merged_paths(root, _local_merge_refs(sizing) or [])
    if not paths:
        return
    shown = ", ".join(paths[:8]) + (" ..." if len(paths) > 8 else "")
    raise AskStageError(
        f"{MERGE_WRITES_EMPTY}: {sizing_rel} asks for a local branch merge but no staged row declares a write; "
        f"declare the merged paths ({shown})"
    )


_EXCLUSION_CUE = re.compile(
    r"\b(?:do not|don't|dont|must not|never|should not|shall not)\s+(?:touch|modify|edit|change|write|stage|commit|revert)\b"
    r"|\bnot to be (?:touched|modified|edited|changed)\b|\bleave\b[^.\n]*\balone\b|\bout of scope\b",
    re.IGNORECASE,
)
_PATH_TOKEN = re.compile(r"[\w.\-]+(?:/[\w.\-]+)+/?|[\w\-]+\.\w+")


def _excluded_by_ask(sizing: Mapping, writes: Sequence[str]) -> dict[str, str]:
    """Map each of `writes` the sizing's intent or register rows name inside a do-not-touch sentence to that sentence (first match).

    A path matches by equality, or by a directory token it sits under. Trap: lexical only; a path
    described in prose without being spelled out is not caught."""
    texts: list[str] = [str(sizing.get("intent") or "")]
    register = sizing.get("requirement_register")
    for row in register if isinstance(register, list) else ():
        if isinstance(row, Mapping):
            texts.extend(str(v) for v in row.values() if isinstance(v, str))
    named: dict[str, str] = {}
    for text in texts:
        for sentence in re.split(r"(?<=[.!?])\s+|\n", text):
            if _EXCLUSION_CUE.search(sentence) and not is_conditional(sentence):
                for t in _PATH_TOKEN.findall(sentence):
                    named.setdefault(t.rstrip(".,;:)\"'`").lstrip("(\"'`"), sentence.strip())
    out: dict[str, str] = {}
    for w in writes:
        norm = str(w).replace("\\", "/")
        for n, sentence in named.items():
            if n and (norm == n or (n.endswith("/") and norm.startswith(n))):
                out[w] = sentence
                break
    return out


LIVE_RUN_WRITE_OVERLAP = "live-run-write-overlap"
STAGE_RECEIPT_MISSING = "stage-receipt-missing"
STAGE_CLAIM_STALLED = "stage-claim-stalled"
LIVE_OVERLAP_DEADLINE_S = 0.5
LIVE_OVERLAP_RETRY_DEADLINE_S = 1.0


_STAMP_DATE_RE = re.compile(r"^(?P<head>.*-)\d{8}(?P<tail>T\d{6}-[0-9a-f]{6})$")


def _held_token_records(root: Path) -> Optional[list[dict]]:
    """`run_token.held_records(root)` read once for an overlap check; None when the listing is unreadable."""
    from coordinator_core.ops.dispatch_emit import run_token

    try:
        return run_token.held_records(root)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _recorded_run_ids(
    root: Path, hits: Mapping[str, list[str]], held_records: Optional[list[dict]] = None
) -> dict[str, list[str]]:
    """`hits` re-keyed by each run's exact recorded id (the run-token record's), so a pasted
    `dispatch.release_run_token` finds it. A hit id with no record whose only difference from exactly
    one held record is the stamp's date digits maps to that record; any other id stays as given.
    `held_records` is the caller's one read of the token listing (`_held_token_records`)."""
    if held_records is None:
        held_records = _held_token_records(root)
    if held_records is None:
        return dict(hits)
    try:
        held = [r["run_id"] for r in held_records]
    except (KeyError, TypeError):
        return dict(hits)
    known = set(held)
    out: dict[str, list[str]] = {}
    for rid, paths in hits.items():
        exact = rid
        match = None if rid in known else _STAMP_DATE_RE.match(rid)
        if match is not None:
            near = {
                h for h in known
                if (m := _STAMP_DATE_RE.match(h)) and m["head"] == match["head"] and m["tail"] == match["tail"]
            }
            if len(near) == 1:
                exact = next(iter(near))
        out.setdefault(exact, []).extend(p for p in paths if p not in out.get(exact, ()))
    return out



_chain_kin = run_lineage.chain_kin
_lineage_kin = run_lineage.lineage_kin


STAGE_WAIT_PARKED = "stage-wait"


class StageWaiting(AskStageError):
    """The stage's writes overlap only live engine runs: `wait` is its `stage_wait` record, its run token
    stays live, and the blocker's end wakes it. A subclass of `AskStageError` so a caller that does not
    know it still reports a stop; `_run_ask_stage` turns it into the non-halting `parked` reply."""

    def __init__(self, message: str, wait: dict) -> None:
        super().__init__(message)
        self.wait = wait


class JointLandStarted(AskStageError):
    """A refire of a `co_tenant_cycle` halt started (or found) the cycle's joint landing instead of staging a
    re-run: `receipt` is `joint_land_receipt.start`'s reply and `applied` names the landing; `_run_ask_stage`
    replies with them."""

    def __init__(self, message: str, receipt: dict, applied: list) -> None:
        super().__init__(message)
        self.receipt = receipt
        self.applied = applied


def _co_tenant_cycle_landing(root: Path, run_id: str, prior: str) -> Optional[dict]:
    """The refire-binding site's co_tenant_cycle branch: when the bound halted run `prior` halted
    `co_tenant_cycle` and `co_tenant_cycle.cycle_through` closes from one of the runs it needs, start the cycle's
    joint landing and return `{receipt, applied}`; None for any other halt or when no cycle closes."""
    from coordinator_core.ops.dispatch_emit import co_tenant_cycle, joint_land_receipt
    from coordinator_core.ops.dispatch_emit.halt_refire import refire_applied

    if not prior:
        return None
    try:
        marker = halted_run.read_strict(record_dir(root, prior))
    except (ValueError, OSError):
        return None
    if not marker or marker.get("status") != halted_run.STATUS_HALTED or marker.get("halted") != co_tenant_cycle.CAUSE_CYCLE:
        return None
    cycle = next(
        (cyc for owner in co_tenant_cycle.needs(root, prior) if (cyc := co_tenant_cycle.cycle_through(root, prior, owner))),
        None,
    )
    if cycle is None:
        return None
    leg_key = None
    stored = joint_land_receipt.read(root, cycle)
    if stored is not None and stored.get("status") == joint_land_receipt.REFUSED:
        from coordinator_core.ops.dispatch_emit import land_run_joint

        leg_key, _refusal = land_run_joint.current_leg_key(root, cycle)
    receipt = joint_land_receipt.start(root, cycle, leg_key=leg_key)
    return {"receipt": receipt, "applied": refire_applied(prior, co_tenant_cycle.CAUSE_CYCLE, None)}


def release_remedy(run_ids: Sequence[str]) -> str:
    """The `dispatch.release_run_token` call per run id, `; `-joined: what the EM runs for a blocker it
    knows is dead (a TaskStop-killed run keeps its token live for the full TTL)."""
    return "; ".join(f'dispatch.release_run_token {{"run_id": "{rid}"}}' for rid in sorted(run_ids))


def _blockers_last_activity(root: Path, run_ids: Iterable[str]) -> dict[str, float]:
    """Epoch of each blocking run's last activity: the later of its stage stamp and its newest run
    artifact (`warp_run_deliverable._own_activity_epoch`), so a run whose stamp sits at `staged` while
    its agents complete reads live. A run with no readable signal is omitted."""
    from coordinator_core.ops.warp_run_deliverable import _own_activity_epoch

    out: dict[str, float] = {}
    for rid in run_ids:
        try:
            epoch = _own_activity_epoch(root, rid)
        except (OSError, ValueError):
            continue
        if epoch is not None:
            out[rid] = epoch
    return out


def _park_activity_note(wait: Mapping[str, object]) -> str:
    """` (last activity: <run>: <ISO UTC>; ...)` from a park record, empty when it carries none."""
    seen = wait.get("last_activity")
    if not isinstance(seen, dict) or not seen:
        return ""
    return " (last activity: " + "; ".join(f"{rid}: {stamp}" for rid, stamp in sorted(seen.items())) + ")"


def _submission_blocker_pending(root: Path, blocker: Mapping[str, str]) -> bool:
    """True while the blocker run has not ended (`run_end`: a halted or landed marker or a retired token) or landed (`run_landed`)."""
    from coordinator_core.ops.dispatch_emit import run_token

    ref = blocker["ref"]
    if blocker["kind"] == "run_landed":
        return not run_token._run_landed(root, ref)
    if run_token.is_live(root, ref):
        return True
    try:
        marker = halted_run.read_strict(record_dir(root, ref))
    except (OSError, ValueError):
        marker = None
    return not (marker or run_token._present(root, ref, retired=True))


def _park_on_submission_blockers(
    root: Path, run_id: str, sizing: Optional[Mapping], writes: Sequence[str]
) -> Optional[dict]:
    """The `stage_wait` record parking the run on its sizing's pending `stage_blockers`; None when none is pending."""
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract, run_token, stage_wait

    named = ask_fanout_contract.decode_stage_blockers((sizing or {}).get("em_analysis"))
    pending = [b for b in named if _submission_blocker_pending(root, b)]
    if not pending:
        return None
    prior = stage_wait.read(root, run_id)
    if stage_wait.expired(root, run_id):
        remaining, cycle_refusal = _break_wait_cycles(root, run_id, [b["ref"] for b in pending], prior)
        if cycle_refusal:
            stage_wait.clear(root, run_id)
            run_token.consume(root, run_id)
            raise AskStageError(cycle_refusal)
        pending = [b for b in pending if b["ref"] in remaining]
        if not pending:
            stage_wait.clear(root, run_id)
            return None
    return _renew_park(
        root, run_id, pending, writes, prior,
        last_activity=_blockers_last_activity(root, [b["ref"] for b in pending]),
        reason="submission-blocker",
    )


def _break_wait_cycles(
    root: Path, run_id: str, refs: Sequence[str], prior: Optional[Mapping]
) -> tuple[list[str], Optional[str]]:
    """Walk the waiters' records before an expired wait renews: `(refs still blocking, refusal)`.
    A ref whose own wait leads back to `run_id` can never end, so it follows the record's
    `on_blocker_dead`: `proceed` drops it from the returned refs; `surface` returns the refusal naming the
    cycle and its `co_tenant_cycle.joint_remedy`, with the refs unchanged."""
    from coordinator_core.ops.dispatch_emit import co_tenant_cycle, stage_wait

    cycles = {ref: cyc for ref in refs if (cyc := co_tenant_cycle.cycle_through(root, run_id, ref))}
    if not cycles:
        return list(refs), None
    policy = (prior or {}).get("on_blocker_dead", stage_wait.ON_BLOCKER_DEAD[0])
    if policy == "proceed":
        return [ref for ref in refs if ref not in cycles], None
    cycle = next(iter(cycles.values()))
    return list(refs), (
        f"{co_tenant_cycle.CAUSE_CYCLE}: {' -> '.join((*cycle, run_id))} wait on each other and none can end. "
        f"Land them together: {co_tenant_cycle.joint_remedy(cycle)}"
    )


def _renew_park(
    root: Path,
    run_id: str,
    blockers: Sequence[object],
    writes: Sequence[str],
    prior: Optional[Mapping],
    *,
    last_activity: Mapping[str, float],
    reason: str = "",
    overlaps: Optional[Mapping[str, Sequence[str]]] = None,
) -> Optional[dict]:
    """Park `run_id` on `blockers`, keeping its run token. A started or past-deadline record is cleared
    first so the park takes a fresh deadline and the next wake's O_EXCL claim can win; the prior record's
    resume policy, sizing and reason carry over."""
    from coordinator_core.ops.dispatch_emit import run_token, stage_wait

    prior = prior or {}
    if prior and (prior.get("started") or stage_wait.expired(root, run_id)):
        stage_wait.clear(root, run_id)
    owner = run_token._read_rec(root, run_id) or {}
    return stage_wait.park(
        root, run_id, blockers, writes, session_id=owner.get("session_id") or "",
        last_activity=last_activity,
        reason=reason or prior.get("reason") or "",
        sizing_rel=prior.get("sizing_rel") or "",
        resume_action=prior.get("resume_action"),
        on_blocker_dead=prior.get("on_blocker_dead"),
        overlaps=overlaps,
    )


#: Seconds a minted run must have waited before an unstarted one stops reserving files; younger may be mid-stage.
UNSTARTED_MINT_QUIET_S = 600.0


def _unstarted_mint(root: Path, rid: str) -> bool:
    """True when `rid` is only minted: its run stage is absent or `minted` with no fire, no Workflow executing it, and it was minted over `UNSTARTED_MINT_QUIET_S` ago. Any unreadable source is False (the hold stays)."""
    import time

    from coordinator_core.ops.dispatch_emit import co_tenant_owner, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    try:
        stage = read_run_stage(root, rid) or {}
        if stage.get("stage") not in (None, "minted") or stage.get("fire_id") or "staged_at" in stage:
            return False
        minted = run_token.minted_at(root, rid)
        if minted is None or time.time() - minted <= UNSTARTED_MINT_QUIET_S:
            return False
        return not co_tenant_owner._workflow_executing(root, rid)
    except Exception:  # noqa: BLE001 - an unreadable source is no evidence the run is unstarted
        return False


def _without_blocker_withholds(root: Path, hits: Mapping[str, Sequence[str]]) -> dict[str, list[str]]:
    """`hits` minus the paths each blocking run withheld; a run left with no path is no blocker."""
    from coordinator_core.ops.dispatch_emit import live_run_writes, run_withhold

    out: dict[str, list[str]] = {}
    for rid, paths in hits.items():
        try:
            withheld = run_withhold.read([record_dir(root, rid)])
        except ValueError:
            withheld = {}
        kept = live_run_writes.without_withheld(list(paths), withheld)
        if kept:
            out[rid] = kept
    return out


_RECLAIM_SINK: "contextvars.ContextVar[Optional[list]]" = contextvars.ContextVar("stage_reclaim_sink", default=None)
STAGE_RECLAIM = "stage-reclaim"


def _stale_staged(root: Path, rid: str) -> bool:
    """True when `rid` sits at stage `staged` with a known last activity older than
    `warp_run_deliverable.STAGED_STALE_SECONDS` and no executing Workflow. Unknown activity, any other stage
    or any read failure is False (the hold stays)."""
    try:
        from coordinator_core.ops.dispatch_emit import co_tenant_owner
        from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage
        from coordinator_core.ops.warp_run_deliverable import STAGED_STALE_SECONDS, _own_activity_epoch

        if (read_run_stage(root, rid) or {}).get("stage") != "staged":
            return False
        epoch = _own_activity_epoch(root, rid)
        if epoch is None or time.time() - epoch <= STAGED_STALE_SECONDS:
            return False
        return not co_tenant_owner._workflow_executing(root, rid)
    except Exception:  # noqa: BLE001 - an unreadable source is no evidence the run is stale
        return False


def _reclaim_dead_producer_hits(root: Path, run_id: str, hits: Mapping[str, Sequence[str]]) -> dict[str, Sequence[str]]:
    """Retire each blocker in `hits` whose every producer is provably dead (`co_tenant_owner.producers_dead`):
    consume its token, append a `stage_reclaim` line to this run's `notes.jsonl`, and add
    `{run_id, paths, last_activity}` to the active `_RECLAIM_SINK` list. Returns the hits that remain.
    A read error keeps the hold (fail closed)."""
    from datetime import datetime, timezone

    from coordinator_core.ops.dispatch_emit import co_tenant_owner, run_token, stage_wait
    from coordinator_core.session.declared_writes import declare_write

    remaining = dict(hits)
    reclaimed: list[str] = []
    for rid in sorted(hits):
        try:
            dead = co_tenant_owner.producers_dead(root, rid) or _stale_staged(root, rid)
        except Exception:  # noqa: BLE001 - an unreadable verdict keeps the hold
            dead = False
        if dead:
            reclaimed.append(rid)
    if not reclaimed:
        return remaining
    activity = _blockers_last_activity(root, reclaimed)
    sink = _RECLAIM_SINK.get()
    notes = record_dir(root, run_id) / NOTES_FILE
    at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    wrote = False
    for rid in reclaimed:
        paths = list(hits[rid])
        seen = stage_wait.iso_utc(activity[rid]) if rid in activity else None
        try:
            run_token.consume(root, rid, retired_cause={"reason": STAGE_RECLAIM, "by_run_id": run_id})
        except Exception:  # noqa: BLE001 - a failed consume keeps the hold for this blocker
            logging.getLogger(__name__).warning("stage-reclaim consume for %s failed; hold kept", rid)
            continue
        del remaining[rid]
        if sink is not None:
            sink.append({"run_id": rid, "paths": paths, "last_activity": seen})
        line = {"stage_reclaim": rid, "paths": paths, "last_activity": seen, "at": at, "run": run_id}
        if _append_run_note(notes, line):
            wrote = True
        else:
            logging.getLogger(__name__).warning("stage-reclaim note for %s not written", rid)
    if wrote:
        declare_write(notes)
    return remaining


def _append_run_note(notes: Path, line: Mapping) -> bool:
    """Append `line` as one JSON line to `notes`, creating its directory; False when the write fails."""
    from coordinator_core.atomic_append import append_line

    try:
        notes.parent.mkdir(parents=True, exist_ok=True)
        append_line(notes, (json.dumps(line, ensure_ascii=False) + "\n").encode("utf-8"))
    except OSError:
        return False
    return True


def _record_overlap_skip(root: Path, run_id: str) -> None:
    """Append an `overlap_check_skipped` line to the run's `notes.jsonl`; a failed write is logged."""
    from datetime import datetime, timezone

    from coordinator_core.session.declared_writes import declare_write

    notes = record_dir(root, run_id) / NOTES_FILE
    at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if not _append_run_note(notes, {"overlap_check_skipped": True, "at": at, "run": run_id}):
        logging.getLogger(__name__).warning("overlap-skip note for %s not written", run_id)
        return
    declare_write(notes)


def _refuse_live_write_overlap(root: Path, run_id: str, writes: Sequence[str]) -> Optional[dict]:
    """Return None when no other live run's staged footprint intersects `writes`. A run whose every
    producer is provably dead (`co_tenant_owner.producers_dead`) is reclaimed first (its token consumed,
    a `stage_reclaim` note and a `_RECLAIM_SINK` entry recorded) and no longer counts as a hit. When every
    intersecting run is a live run of this engine (`run_token.is_live`) or one still landing
    (`run_token.landing_held`), park instead: keep the token
    and return the `stage_wait` record naming them, renewing a past-deadline wait. Otherwise raise
    AskStageError `live-run-write-overlap` naming each such run, and release this run's token so the
    refusal ends the run.
    The check and the footprint claim are one locked index mutation (`live_run_index.claim`), so two
    stages cannot both pass. When the claim cannot be made (no lock, stalled store, no common dir) or
    outlives LIVE_OVERLAP_DEADLINE_S, it degrades to the read-only `live_footprints` check. A read
    outliving that deadline gets one further wait of LIVE_OVERLAP_RETRY_DEADLINE_S on the same thread,
    then the check is skipped with a logged advisory and a `notes.jsonl` line: the pre-check never
    aborts a stage.
    Trap: a claim that outlives the deadline keeps running on its daemon thread and may still write
    markers after this call returns or after `consume` released them; `over()` pruning reaps them."""
    import logging
    import threading

    from coordinator_core.ops.dispatch_emit import live_run_index, live_run_writes, run_token, stage_wait

    def within_deadline(fn) -> tuple[list, threading.Thread]:
        box: list = []

        def call() -> None:
            try:
                box.append(fn())
            except BaseException as exc:  # noqa: BLE001 - surfaced by the caller
                box.append(exc)

        worker = threading.Thread(target=call, daemon=True)
        worker.start()
        worker.join(LIVE_OVERLAP_DEADLINE_S)
        return box, worker

    claimed, _ = within_deadline(lambda: live_run_index.claim(root, run_id, writes))
    if claimed and isinstance(claimed[0], BaseException):
        raise claimed[0]
    hits = claimed[0] if claimed else None
    if hits is None:
        box, worker = within_deadline(lambda: live_run_writes.live_footprints(root, exclude_run_id=run_id))
        if not box:
            worker.join(LIVE_OVERLAP_RETRY_DEADLINE_S)
        if not box:
            logging.getLogger(__name__).warning(
                "live-run-write-overlap check skipped: footprint read exceeded %ss",
                LIVE_OVERLAP_DEADLINE_S + LIVE_OVERLAP_RETRY_DEADLINE_S,
            )
            _record_overlap_skip(root, run_id)
            return None
        if isinstance(box[0], BaseException):
            raise box[0]
        hits = {
            rid: paths
            for rid, paths in live_run_writes.overlaps(writes, box[0]).items()
            if not live_run_index.run_is_stale(root, rid)
        }
    if hits:
        hits = _without_blocker_withholds(root, hits)
    if hits:
        from coordinator_core.ops.dispatch_emit import blocker_check

        # invariant: a run only minted is started later and then checks overlap itself; holding it here deadlocks a chain that runs it after this run.
        hits = {
            rid: paths for rid, paths in hits.items()
            if not blocker_check.run_terminal(root, rid) and not _unstarted_mint(root, rid)
        }
    if hits:
        held = _held_token_records(root)
        hits = _recorded_run_ids(root, hits, held)
        kin = _chain_kin(root, run_id, hits, held)
        hits = {rid: paths for rid, paths in hits.items() if rid not in kin}
    if hits:
        hits = _reclaim_dead_producer_hits(root, run_id, hits)
    if not hits:
        stage_wait.clear(root, run_id)
        return None
    activity = _blockers_last_activity(root, hits)
    named = "; ".join(
        f"{rid}: {', '.join(paths)} (last activity {stage_wait.iso_utc(activity[rid]) if rid in activity else 'unknown'})"
        for rid, paths in sorted(hits.items())
    )
    release = release_remedy(list(hits))
    if all(run_token.is_live(root, rid) or run_token.landing_held(root, rid) for rid in hits):
        prior = stage_wait.read(root, run_id)
        cycle_refusal = None
        blockers = sorted(hits)
        if stage_wait.expired(root, run_id):
            blockers, cycle_refusal = _break_wait_cycles(root, run_id, blockers, prior)
            if not blockers and not cycle_refusal:
                stage_wait.clear(root, run_id)
                return None
        if cycle_refusal is None:
            parked = _renew_park(
                root, run_id, blockers, writes, prior, last_activity=activity,
                overlaps={rid: hits[rid] for rid in blockers if rid in hits},
            )
            if parked is not None:
                return parked
        else:
            stage_wait.clear(root, run_id)
            run_token.consume(root, run_id)
            raise AskStageError(cycle_refusal)
    stage_wait.clear(root, run_id)
    run_token.consume(root, run_id)
    raise AskStageError(
        f"{LIVE_RUN_WRITE_OVERLAP}: writes overlap live run {named}. Resubmit when it lands, "
        f"or release a run only if its last activity is old and it has ended: {release}."
    )


KEPT_HUNKS_DRIFTED = "kept-hunks-drifted"
FOREIGN_DRIFT_OWNER = "unclaimed"


def _kept_review_paths(
    root: Path,
    run_id: str,
    record: Path,
    resume_snap: Optional[resume_snapshot.Snapshot],
    declared: Sequence[str],
    plan: str,
) -> tuple[tuple[str, ...], bool]:
    """Return undeclared kept-review paths and whether the owned plan's audited repin was verified.
    Raises AskStageError `kept-hunks-drifted` naming each recorded path whose bytes moved, except a path
    with a live owner, a sole halted peer outside known checkpoint write scope, or a path the
    checkpoint manifests establish as foreign. That drift is noted in `notes.jsonl` and the path
    stays untouched and out of the kept-review chunk.
    Trap: reads kept.json directly, never `snap.kept` -- a record holding only `post_checkpoint` keeps no row."""
    dirs = [record]
    kin: list[str] = []
    if resume_snap is not None and resume_snap.kept_run and resume_snap.kept_run != run_id:
        dirs.append(record_dir(root, resume_snap.kept_run))
        kin.append(resume_snap.kept_run)
    owned = {kept_work._norm(p) for p in declared}
    holding: set[str] = set()
    drifted: dict[str, list[tuple[Path, str]]] = {}
    for rdir in dirs:
        held, moved = kept_work.kept_post_checkpoint(root, rdir)
        holding.update(held)
        recorded = kept_work.read(rdir)[kept_work.POST_CHECKPOINT_KEY]
        for path in moved:
            drifted.setdefault(path, []).append((rdir, recorded.get(path, "")))
    holding -= owned
    plan_drift = drifted.get(plan, [])
    repinned = len(plan_drift) == 1 and kept_work.audited_register_repin(root, plan, *plan_drift[0])
    if repinned and plan not in owned:
        holding.add(plan)
    if repinned:
        drifted.pop(plan, None)
    for p in owned:
        drifted.pop(p, None)
    if drifted:
        sources = dict.fromkeys(rdir for entries in drifted.values() for rdir, _ in entries)
        ledger = requirements_ledger
        links = (ledger.RESUMED_FROM_FIELD, ledger.CHAIN_PARENT_FIELD)
        prior = dict.fromkeys(
            rid
            for source in tuple(sources)
            for rid, _ in ledger._linked_runs(root, source.name, ledger.read_run(source) or {}, links)
        )
        lineage = dict.fromkeys([*sources, *(record_dir(root, rid) for rid in prior)])
        checkpoint_writes: set[str] = set()
        known_scope = True
        damaged_scope = False
        try:
            for directory in lineage:
                scope = kept_work.manifest_paths((directory,))
                if scope is not None:
                    checkpoint_writes.update(scope)
                    continue
                known_scope = False
                try:
                    (directory / "manifest.json").lstat()
                except FileNotFoundError:
                    continue
                damaged_scope = True
                break
        except (OSError, kept_work.WideningEvidenceError):
            damaged_scope = True
        if damaged_scope:
            checkpoint_writes = {key for p in drifted if (key := kept_work._norm(p))}
            known_scope = False
        shared = kept_work.shared_drift(
            root, drifted, run_id, (*kin, *prior), checkpoint_writes=checkpoint_writes,
        )
        for p in drifted:
            if p not in shared and (holder := _live_attributed_holder(root, p, run_id, (*kin, *prior))):
                shared[p] = holder
        if known_scope:
            for p in drifted:
                if p not in shared and kept_work._norm(p) not in checkpoint_writes:
                    shared.setdefault(p, FOREIGN_DRIFT_OWNER)
        if shared:
            _record_shared_kept_drift(record, run_id, shared)
            for p in shared:
                drifted.pop(p)
                holding.discard(p)
    if drifted:
        named = "; ".join(
            f"{p} (recorded {', '.join(blob for _, blob in sources)})"
            for p, sources in sorted(drifted.items())
        )
        raise AskStageError(f"{KEPT_HUNKS_DRIFTED}: recorded post-checkpoint hunks changed since the halt: {named}. Restore the recorded bytes (or land them), then re-fire.")
    return tuple(sorted(holding)), repinned


def _live_attributed_holder(root: Path, path: str, run_id: str, kin: Iterable[str]) -> Optional[str]:
    """The id of another live run whose own-edits journal or write prints name `path`, else None.
    Excludes `run_id` and `kin`. Reads only; an unreadable record names no holder."""
    from coordinator_core.ops.dispatch_emit import co_tenant_owner, run_token, run_write_prints

    key = kept_work._norm(path)
    if key is None:
        return None
    skip = {run_id, *kin}
    try:
        for rid in sorted(co_tenant_owner._live_footprints(root, run_id)):
            if rid in skip or not run_token.is_live(root, rid):
                continue
            if run_write_prints._run_holds(root, rid, key):
                return rid
    except (OSError, ValueError):
        return None
    return None


def _record_shared_kept_drift(record: Path, run_id: str, shared: Mapping[str, str]) -> None:
    """One `kept_shared_drift` notes line per path whose recorded bytes moved under another run's edit; best-effort."""
    import json
    from datetime import datetime, timezone

    from coordinator_core.atomic_append import append_line
    from coordinator_core.session.declared_writes import declare_write

    at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    notes = record / NOTES_FILE
    try:
        notes.parent.mkdir(parents=True, exist_ok=True)
        for path, owner in sorted(shared.items()):
            obj = {"kept_shared_drift": path, "owner_run": owner, "at": at, "run": run_id}
            append_line(notes, (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
        declare_write(notes)
    except OSError:
        pass


CLAIM_LOCK_WAIT_SECS = 0.08  # inside the 500ms budget; expiry replies PLAN-LOCK-BUSY


def _void_ledger_retired(
    root: Path, run_id: str, plan_path: Path, retired_rows: Sequence[str], *, restore_run: str | None,
) -> tuple[tuple[str, ...], bool]:
    """Void each open unlanded plan row a ledger replan named in `retired_rows` (disposition `voided`, detail
    naming `run_id`) and return `(the retired ids, whether the plan was rewritten)`. A voided row is a no-op;
    an id the spine lacks is only reported; an unparseable spine retires nothing (the stage's own parse refuses it). A landed, coded or otherwise closed id refuses before any write."""
    ids = tuple(dict.fromkeys(str(i) for i in retired_rows))
    try:
        parse = _parse_plan(root, plan_path, plan_path.read_text(encoding="utf-8"), restore_run=restore_run, resume=True)
    except (InvalidChangeKindError, SpineReadError):
        return (), False
    plan_posix = _rel(root, plan_path)
    snap = resume_snapshot.read(root, run_id, plan_posix)
    barred = snap.not_to_run if snap is not None else frozenset()
    landed = {e.get("id") for e in parse.exclusions if e.get("reason") == "checkpoint-landed"}
    refused: list[str] = []
    to_void: list[str] = []
    for rid in ids:
        raw = parse.raw_by_id.get(rid)
        if raw is None:
            continue
        disposition = str(raw.get("disposition") or "open")
        if disposition == "voided":
            continue
        if rid in barred or rid in landed or disposition != "open":
            refused.append(rid)
        else:
            to_void.append(rid)
    if refused:
        raise AskStageError(f"ledger replan retired landed, coded or closed row(s): {sorted(refused)}")
    if not to_void:
        return ids, False
    from coordinator_core.ops import plan_tasks_mutate

    reason = f"superseded by ledger replan of {run_id}"
    reply = plan_tasks_mutate._resolve(
        plan_posix,
        [{"id": rid, "disposition": "voided", "reason": reason, "actor": "ask.stage"} for rid in to_void],
        root,
        root,
    )
    if reply.get("exit_code") != 0:
        raise AskStageError(f"ledger replan could not void {to_void}: {reply.get('error')}")
    return ids, True


def _claim_register_rows(root: Path, plan_path: Path) -> None:
    """Claim into `plan_path`'s `register_claims.rows` every row of the register it names that they omit.
    A plan with no readable claims or register is left as it is."""
    from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw
    from coordinator_core.ops import requirement_register as rr

    split = split_frontmatter(plan_path.read_text(encoding="utf-8"))
    sizing_rel, _ =rr.plan_claims(split.fm_text) if split is not None else (None, frozenset())
    sizing = contained_path(root / sizing_rel, [root]) if sizing_rel else None
    register = None
    if sizing is not None:
        try:
            register = rr.read_register(sizing.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            register = None
    if register is None:
        return

    raw = plan_path.read_bytes()
    crlf = b"\r\n" in raw
    try:
        unchanged = rr.claim_rows_plan_text(raw.decode("utf-8").replace("\r\n", "\n"), register)[0] == raw.decode("utf-8").replace("\r\n", "\n")
    except (ValueError, UnicodeDecodeError):
        unchanged = False
    if unchanged:
        return

    def mutate(old: str) -> str:
        try:
            new = rr.claim_rows_plan_text(old.replace("\r\n", "\n"), register)[0]
        except ValueError as exc:
            raise MutateAbort(str(exc)) from exc
        return new.replace("\n", "\r\n") if crlf else new

    try:
        locked_rmw(plan_path, mutate, repo_root=root, timeout=CLAIM_LOCK_WAIT_SECS)
    except MutateAbort:
        return
    except LockTimeout as exc:
        raise AskStageError(
            f"PLAN-LOCK-BUSY: _claim_register_rows waited {CLAIM_LOCK_WAIT_SECS}s for the lock on "
            f"{_rel(root, plan_path)}; another writer holds it. Re-fire dispatch.ask_stage."
        ) from exc


def _missing_register_rows(
    fm_text: str, run_sizing_rel: Optional[str], run_sizing: Optional[Mapping]
) -> tuple[Optional[str], list]:
    """`(claimed_sizing, ids)`: the row ids of the register the plan claims against that its
    `register_claims.rows` omit and no ruling retires. `ids` is empty when the plan claims
    against another sizing than the run's, or carries no register."""
    from coordinator_core.ops import requirement_register as rr

    claimed_sizing, claimed = rr.plan_claims(fm_text)
    cited = read_fm_field_unquoted(fm_text, "sizing_object")
    if not claimed_sizing or claimed_sizing != rr._plan_key(cited) or claimed_sizing != rr._plan_key(run_sizing_rel):
        return claimed_sizing, []
    rows = [
        r for r in ((run_sizing or {}).get("requirement_register") or {}).get("rows") or []
        if isinstance(r, Mapping)
    ]
    ruled_out = [
        r.get(rr.ROW_ID) for r in rows
        if r.get(rr.ROW_STATUS) in (rr.STATUS_DEFERRED, rr.STATUS_WAIVED) and not rr._unruled(r)
    ]
    return claimed_sizing, list(rr.unclaimed_ids(rows, claimed, exclude=ruled_out))


def _settle_unclaimed_register_rows(
    root: Path, plan_path: Path, fm_text: str, plan_posix: str,
    run_sizing_rel: Optional[str], run_sizing: Optional[Mapping],
    owned_elsewhere: frozenset = frozenset(),
) -> list[str]:
    """Claim into the plan every register row it omits, re-checking after each claim; raise
    AskStageError REGISTER-ROWS-UNCLAIMED only when a claim left a row omitted.
    `owned_elsewhere` (a scoped stage: the `register_rows` of plan rows outside `only_rows`) are not omitted.
    Returns the ids it claimed: a claim is frontmatter only, so no plan row serves them yet."""
    from coordinator_core.ops.dispatch_emit.halt_remedy_class import remedy_or_halt

    _, missing = _missing_register_rows(fm_text, run_sizing_rel, run_sizing)
    missing = [m for m in missing if str(m) not in owned_elsewhere]
    if not missing:
        return []
    claimed_ids = list(missing)

    def claim(_n: int) -> None:
        nonlocal fm_text, missing
        _claim_register_rows(root, plan_path)
        split = split_frontmatter(plan_path.read_text(encoding="utf-8"))
        fm_text = split.fm_text if split is not None else fm_text
        _, missing = _missing_register_rows(fm_text, run_sizing_rel, run_sizing)
        missing = [m for m in missing if str(m) not in owned_elsewhere]
        if missing:
            raise RuntimeError(f"register row(s) {', '.join(missing)} still omitted")

    halt = remedy_or_halt(
        REGISTER_ROWS_UNCLAIMED_REFUSAL, claim,
        lambda _f: AskStageError(
            f"{REGISTER_ROWS_UNCLAIMED_REFUSAL}: {plan_posix} omits register row(s) "
            f"{', '.join(missing)} in register_claims.rows after the in-run claim; refire once the plan names each row. "
            f"{'; '.join(_f)}"
        ),
    )
    if halt is not None:
        raise halt
    return claimed_ids


def _replan_pending(root: Path, run_id: str, plan_posix: str, prior: str = "") -> bool:
    """True when a persisted, unabsorbed revision under `run_id` or its resume chain (`prior` first) promises the replan that clears a widened premise."""
    from coordinator_core.ops.dispatch_emit.revise_absorb import promises_replan

    return promises_replan(root, run_id, plan_posix, (prior,) if prior else ())


def _carried_fence(record: Path) -> Optional[list]:
    """The write fence of a selected-rows stage this restage replaces, unchanged; None for any other run.

    invariant: the fence never grows with the restaged rows, so a restage cannot widen an approved selection."""
    try:
        stage = json.loads((record / "run-stage.json").read_text(encoding="utf-8"))
        prior = json.loads((record / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not (isinstance(stage, dict) and stage.get(FENCE_KEY) and isinstance(prior, dict)):
        return None
    fence = prior.get(FENCE_KEY)
    return fence if isinstance(fence, list) else None


def _exact_pin_for_stage(root: Path, run_id: str, prior: str, declared_writes: Sequence[str]) -> tuple[str, ...]:
    """The exact test list this stage obeys, re-validated with the plan's declared test writes as `created`;
    () for a run with no pin. A run with no pin of its own inherits its `prior` run's, which
    `halt_refire.inherit_predecessor_state` does not copy. Raises `AskStageError` on an unreadable pin or an
    entry that no longer resolves."""
    from coordinator_core.ops.dispatch_emit import exact_tests

    try:
        pin = exact_tests.read_pin(root, run_id)
        if pin is None and prior and prior != run_id:
            pin = exact_tests.read_pin(root, prior)
            if pin is not None:
                exact_tests.write_pin(root, run_id, pin)
        if pin is None:
            return ()
        created = [w for w in declared_writes if _is_test_file(PurePosixPath(w.replace("\\", "/")))]
        return exact_tests.validate(root, pin, created=created)
    except exact_tests.ExactTestsRefused as exc:
        raise AskStageError(f"exact test list is no longer honoured: {'; '.join(exc.problems)}") from exc
    except exact_tests.ExactTestsPinError as exc:
        raise AskStageError(str(exc)) from exc


def _in_sizing_memo(fn):
    """Run `fn` inside one `sizing_memo` scope: the sizing its stage re-reads is parsed once."""

    @wraps(fn)
    def run(*args, **kwargs):
        with sizing_memo():
            return fn(*args, **kwargs)

    return run


def _JUDGE_ROW_TYPES() -> frozenset[str]:
    """Agent types that judge a row; a row on one keeps it, and none binds as an author."""
    from coordinator_core.ops.dispatch_emit import completion_gate

    return frozenset({completion_gate.JUDGE_AGENT, REVIEWER_AGENT_TYPE})


def widen_row_bindings(dirs: Sequence[Path]) -> tuple[dict[str, str], dict[str, list[dict]]]:
    """``({row: author}, {row: [{path, receipt}]})`` from ``widen_row.jsonl`` across the record ``dirs``.

    The last author recorded for a row wins; the external-scope list holds each ``scope: external`` path once, in
    first-seen order. A judge agent type never binds as an author (the ledger refuses it; compose re-checks). Never raises."""
    from coordinator_core.ops.dispatch_emit import run_add_writes

    judges = _JUDGE_ROW_TYPES()
    authors: dict[str, str] = {}
    external: dict[str, list[dict]] = {}
    for d in dirs:
        try:
            text = (Path(d) / run_add_writes.WIDEN_ROW_FILE).read_text(encoding="utf-8")
        except (OSError, ValueError):
            continue
        for line in text.splitlines():
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            chunk = obj.get("chunk") if isinstance(obj, dict) else None
            if not isinstance(chunk, str) or not chunk:
                continue
            author = obj.get("author")
            if isinstance(author, str) and author.strip() and author.strip() not in judges:
                authors[chunk] = author.strip()
            path, receipt = obj.get("path"), obj.get("receipt")
            if obj.get("scope") == "external" and isinstance(path, str) and path and isinstance(receipt, str):
                held = external.setdefault(chunk, [])
                if not any(e["path"] == path for e in held):
                    held.append({"path": path, "receipt": receipt})
    return authors, external


def external_scope_clause(entries: Sequence[Mapping]) -> str:
    """The brief paragraph naming a row's recorded external-scope writes, each absolute with its receipt; "" for none."""
    if not entries:
        return ""
    lines = "\n".join(f"- {e['path']} (receipt {e['receipt']})" for e in entries)
    return "External write scope (recorded outside the repo, never committed):\n" + lines


@_in_sizing_memo
def stage(
    repo_root: Path,
    *,
    run_id: str,
    plan_rel: Optional[str] = None,
    sizing_rel: Optional[str] = None,
    writes: Sequence[str] = (),
    gated: Sequence[Mapping] = (),
    cross_repo_approved: bool = False,
    session_id: Optional[str] = None,
    commit_sizing_rel: Optional[str] = None,
    only_rows: Optional[Sequence[str]] = None,
    ledger_resume: bool = False,
    claim_register_rows: bool = False,
    pivot_resume: bool = False,
    kept_rows: Optional[Sequence[str]] = None,
    retired_rows: Optional[Sequence[str]] = None,
    prime_review: Optional[Mapping] = None,
    classify_receiver: Optional[Callable[[str, bool], object]] = None,
    plan_parse: Optional["_PlanParse"] = None,
    family_report: Optional[dict] = None,
    target_reasons: Optional[dict] = None,
    gate_hashes: Optional[dict] = None,
    exact_rows: bool = False,
    slot_granted: Optional[Collection[str]] = None,
    review_only: bool = False,
    set_aside_problems: Optional[list] = None,
) -> StageManifest:
    """Stage the run for `plan_rel`, or for the XS sizing `sizing_rel` (minted to X1 over `writes`).

    `slot_granted`, when given, is the set of `needs_slot` row ids the current slot grant admits (the caller
    already read the grant for the receipt); `None` reads it here. A granted row is not in `slot_withheld`.

    `gate_hashes`, when given, is filled with `{row_id: sha256}` of each row text the ruling gate judged.
    `family_report`, when given, is filled with `_family_routing_report`'s `family_routes` / `warnings`.
    `target_reasons`, when given, is filled with `{test target: reason}` for each of the manifest's `test_targets`
    whose source this stage tagged (declared-by-plan, declared-by-sizing, locator-scope, resume-own-scope,
    run-writes-test-file); a target the exact pin supplies carries no tag.

    `only_rows` (a resume: the halted plan's incomplete row ids) stages just those rows; the rest
    are landed, so an edge onto one is satisfied. A resume row the re-plan retired is reported in the
    manifest's `retired_resume_rows`, not refused. A resume whose rows are all owed or gated
    returns a manifest with no rows and the owed/gated lists.
    `ledger_resume=True` (an all-landed plan resumed at its ledger) admits a spine with zero
    dispatchable rows and returns a whole manifest with rows []; the default refuses it.
    `claim_register_rows=True` (a ledger re-plan) first adds every register row the plan's
    `register_claims.rows` omit to its claims and re-pins them, so the plan the re-plan revised
    claims the rows a later revise minted.
    `pivot_resume=True` (a PIVOT-halted refire replanned from scratch) retires every requested id the
    spine no longer holds, so it lands in `retired_resume_rows`; a requested id still present stays staged.
    With `kept_rows` (the leg's kept ids, `[]` for none) it also requests the snapshot's open unlanded
    rows and retires each one outside `kept_rows`, whether or not the spine still holds it.
    `retired_rows` (a ledger replan's superseded rows) are voided in the plan (`disposition: voided`, detail
    naming this run) before the plan is read, never staged even when `only_rows` names them, and reported in
    `retired_resume_rows`; a landed, coded or closed id refuses before any write. `prime_review` is recorded
    in the manifest payload.
    `review_only` (or a review-only sizing) moves no executor row's report. `set_aside_problems`, when
    given, is filled with the archives refused as a row's report.
    `exact_rows=True` stages exactly `only_rows`: no resume-snapshot widening, no pivot additions, no
    open-edge closure; an open edge target outside `only_rows` refuses.
    `plan_parse` is the handler's one parse of an unmodified full plan; it is ignored under
    `claim_register_rows` or a void, which rewrite the plan first.
    """
    for _memo in (_resolved_root, _resolved_dir, _rel_dir):
        _memo.cache_clear()
    root = Path(repo_root)
    if not safe_id(run_id):
        raise AskStageError(f"run_id {run_id!r} is not a single safe path segment")
    if bool(plan_rel) == bool(sizing_rel):
        raise AskStageError("name exactly one of plan_rel and sizing_rel")
    if sizing_rel:
        planned = _sizing_plan_edge(root, sizing_rel)
        if planned:
            plan_rel, commit_sizing_rel, sizing_rel = planned, sizing_rel, None
    xs_mint_stage = bool(sizing_rel)

    run_dir = contained_path(root / RUN_DIR_ROOT / run_id, [root / RUN_DIR_ROOT])
    if run_dir is None:
        raise AskStageError(f"run dir for {run_id!r} escapes {RUN_DIR_ROOT}")
    try:
        record = record_dir(root, run_id)
    except ValueError as exc:
        raise AskStageError(str(exc)) from exc

    # Frozen before the stage's first colliding mutation of a declared path (restore, mint, briefs):
    # a path the stage itself goes on to create reads absent here, never as its created bytes.
    preimages: dict[str, Optional[str]] = {}
    baseline_notes: list = []
    if sizing_rel:
        preimages = _freeze_write_preimages(root, sizing_rel, record, writes, baseline_notes)

    from coordinator_core.ops.dispatch_emit.halt_tree_evict import EVICTED_FILE, restore_own_delta

    prior = _refire_prior(record, None)
    landing = _co_tenant_cycle_landing(root, run_id, prior)
    if landing is not None:
        raise JointLandStarted(
            f"co_tenant_cycle halt of run {prior}: joint landing {landing['receipt'].get('status')}",
            landing["receipt"], landing["applied"],
        )
    restore_run = run_id if (record / EVICTED_FILE).is_file() else prior
    if restore_run:
        restored = restore_own_delta(root, record_dir(root, restore_run), restore_run)
        if restored:
            logging.getLogger(__name__).info("refire restore for %s: %s", restore_run, restored)

    excluded: dict[str, str] = {}
    write_conflicts: list[dict[str, str]] = []
    merge_held: list[str] = []
    if sizing_rel:
        sizing = load_sizing(root, sizing_rel)
        run_sizing_rel, run_sizing = sizing_rel, sizing
        _refuse_unapproved_design(sizing, sizing_rel)
        if not any(str(w).strip() for w in writes) and (prior or (record / "manifest.json").is_file()):
            writes = _recorded_xs_writes(root, record, prior)
            records = ([record_dir(root, prior)] if prior else []) + [record]
            merge_held = list(dict.fromkeys(
                p for rec in records for p in _held_in(_recorded_manifest(rec)) if p not in writes
            ))
        if not any(str(w).strip() for w in writes):
            merged = _merge_ask_writes(root, sizing, sizing_rel, session_id)
            if merged is not None:
                writes, merge_held = merged
        excluded = _excluded_by_ask(sizing, writes)
        if excluded and all(w in excluded for w in writes if str(w).strip()):
            write_conflicts = [{"path": p, "sentence": s, "status": "conflict"} for p, s in excluded.items()]
            excluded = {}
        writes = [w for w in writes if w not in excluded]
        _refuse_misrouted_xs_mint(sizing, sizing_rel, writes)
        from coordinator_core.ops.dispatch_emit.sizing_xs_mint import mint_xs_spine

        spine_text, spine_path = mint_xs_spine(
            sizing, sizing_rel=sizing_rel, writes=writes, out_dir=record, gated=gated,
            repo_root=root, conflicts=write_conflicts, pure_merge=_pure_merge(root, sizing),
        )
        _write(spine_path, spine_text)
        plan_path = spine_path
    else:
        usable = _sizing_file(root, commit_sizing_rel) or _recorded_sizing_rel(root, run_id)
        if usable is not None:
            commit_sizing_rel = usable
            plan_rel = _sizing_named_plan(root, plan_rel, commit_sizing_rel)
        plan_path = contained_path(root / plan_rel, [root])
        if plan_path is None or not plan_path.is_file():
            raise AskStageError(f"plan not found under the repo: {plan_rel!r}")
    if claim_register_rows and plan_rel:
        _claim_register_rows(root, plan_path)
    ledger_retired: tuple[str, ...] = ()
    voided_plan = False
    if retired_rows and plan_rel:
        ledger_retired, voided_plan = _void_ledger_retired(
            root, run_id, plan_path, retired_rows, restore_run=restore_run or None,
        )
        if only_rows is not None:
            only_rows = [i for i in only_rows if i not in ledger_retired]
    shared = plan_parse if (plan_rel and not claim_register_rows and not voided_plan) else None
    plan_text = shared.plan_text if shared is not None else plan_path.read_text(encoding="utf-8")
    if not sizing_rel:
        run_sizing_rel = _run_sizing_rel(commit_sizing_rel, plan_text)
        run_sizing = _run_sizing(root, run_sizing_rel)
        # An unloadable sizing_object yields None here and skips the design check (fails open).
        if run_sizing is not None:
            _refuse_unapproved_design(run_sizing, run_sizing_rel)
    plan_posix = _rel(root, plan_path)

    pivot_kept = pivot_resume and kept_rows is not None
    if pivot_kept and only_rows is None:
        only_rows = ()
    if plan_rel:
        unfilled = scaffold_markers(plan_text)
        if unfilled:
            named = ", ".join(f"{k} (line {v})" for k, v in sorted(unfilled.items()))
            raise AskStageError(f"PLAN-SCAFFOLD-UNFILLED: {plan_posix} still carries {named}")
    try:
        with leg("parse"):
            parse = shared if shared is not None and not restore_run else _parse_plan(
                root, plan_path, plan_text, restore_run=restore_run, resume=only_rows is not None,
            )
    except InvalidChangeKindError as exc:
        raise AskStageError(f"INVALID-CHANGE-KIND: {plan_posix}: {exc}") from exc
    except SpineReadError as exc:
        digest = hashlib.sha256(plan_text.encode("utf-8")).hexdigest()[:12]
        raise AskStageError(
            f"SPINE-REFUSED: {plan_posix}: {type(exc).__name__}: {exc} "
            f"[parsed the plan text stage read: {len(plan_text)} chars, sha256 {digest}]"
        ) from exc
    raw_by_id, rows, sibling_roots = parse.raw_by_id, list(parse.rows), parse.sibling_roots
    exclusions = list(parse.exclusions)
    retired_resume: tuple[str, ...] = ()
    resume_snap = resume_snapshot.read(root, run_id, plan_posix) if only_rows is not None else None
    if pivot_kept and resume_snap is not None and not exact_rows:
        only_rows = [*only_rows, *sorted(resume_snap.resume_rows - set(only_rows))]
    if not ledger_resume and resume_snap is None and only_rows is not None and not len(only_rows):
        # An empty resume set with no snapshot names no landed row; the parse already excluded landed and closed rows.
        only_rows = None
    dropped_landed: list = []
    resume_dropped: list[str] = []
    if only_rows is not None:
        full_rows, full_exclusions = rows, exclusions
        register = ((run_sizing or {}).get("requirement_register") or {}).get("rows") or []
        revise_ids = (
            frozenset(str(r.get("id")) for r in register if isinstance(r, Mapping) and r.get("id"))
            if ledger_resume else frozenset()
        )
        rows, exclusions, retired_resume, dropped_landed = _only_rows(
            rows, exclusions, frozenset(only_rows), None if exact_rows else resume_snap, revise_ids,
            pivot_resume, frozenset(kept_rows) if pivot_kept else None, exact_rows,
        )
        if not ledger_resume and not rows and _draft_resume_without_evidence(
            plan_text, dropped_landed, resume_snap
        ):
            rows, exclusions, retired_resume, dropped_landed, resume_snap = full_rows, full_exclusions, (), [], None
        else:
            resume_dropped = _resume_dropped_lines(full_rows, full_exclusions, rows, exclusions, resume_snap)
    if ledger_retired:
        retired_resume = tuple(sorted({*retired_resume, *ledger_retired}))
    ran_premises: dict[str, str] = {}
    if only_rows is not None:
        rows, ran_premises = _settle_ran_premises(rows, raw_by_id, root, plan_posix, run_id)
    if ledger_resume and only_rows is not None:
        reminted = _drop_reminted_em_rows(plan_path, raw_by_id, frozenset(only_rows))
        if reminted:
            rows = [r for r in rows if r.id not in reminted]
            retired_resume = (*retired_resume, *reminted)
    widened = [e for e in exclusions if e.get("reason") == "premise-widened" and e.get("id") in raw_by_id]
    if widened and not _replan_pending(root, run_id, plan_posix, _refire_prior(record, resume_snap)):
        raise AskStageError(
            f"PREMISE-WIDENED: {plan_posix}: "
            + "; ".join(f"{e['id']}: {e.get('detail') or ''}" for e in widened),
            plan_path=plan_posix,
        )
    check_unschedulable_rows(rows, raw_by_id)
    _split = split_frontmatter(plan_text)
    _drift = plan_pin_drift(_split.fm_text, root) if _split is not None else []
    if _drift:
        raise AskStageError(pin_drift_reason(_drift))
    gated = _with_owner_roots(gated_rows(exclusions, raw_by_id))
    owed = [
        OwedRow(id=e["id"], reason=e["reason"], detail=e.get("detail") or "")
        for e in exclusions
        if e.get("reason") in EM_OWNED_REASONS
    ]
    rows, owed = _demote_unregistered_memo_rows(rows, owed, raw_by_id, classify_receiver)
    rows, owed, writes_replan_ids = _route_undeclared_writes(rows, owed)
    rows, owed = _route_parked_rows(rows, owed, _parked_chain(root, run_id))
    try:
        check_cross_repo_writes(rows, root, approved=cross_repo_approved, session_id=session_id)
    except CrossRepoWriteError as exc:
        raise AskStageError(str(exc)) from exc
    try:
        rows, routes, _route_notes = route_rows(rows, root)
    except (RouteAdmissionError, RouteTableError) as exc:
        raise AskStageError(f"route: {exc}") from exc
    # Plan route: the declared set is the parsed rows' writes; freeze before the first stage-owned
    # write below (pm-intent, briefs, the commit-request marker) can collide with one of them.
    # Row-only writes (absent from the sizing freeze) are frozen here too, not skipped: a partial
    # first freeze must not leave them captured live after a stage-owned collision.
    preimages.update(_freeze_write_preimages(
        root, run_sizing_rel, record, [w for r in rows for w in _declared_writes(r) if w not in preimages]
    ))
    # Split, not refuse: runtime_cap is CPU-dependent and a refusal would halt hands-off runs.
    with leg("waves"):
        order = run_order.read_for_sizing(root, run_id, run_sizing_rel) if run_sizing_rel else []
        applied_order, unhonoured_order = priority_report(rows, order) if order else ([], [])
        waves = cap_waves(build_waves(rows, priority=order), sibling_split.runtime_cap())
    from coordinator_core.ops.dispatch_emit.memo_rows import memo_close_only

    blocking_drops = _criterion_blocking_drops(root, exclusions)
    parked_on_predecessor = _park_on_predecessor_runs(root, run_id, blocking_drops, run_sizing, rows)
    if parked_on_predecessor is not None:
        raise parked_on_predecessor
    memo_close = memo_close_only(exclusions, raw_by_id)
    closing_ids = {c["id"] for c in memo_close}
    memo_close_run = bool(memo_close) and not gated and all(o.id in closing_ids for o in owed)
    if (
        not waves and not ledger_resume and not memo_close_run and not (pivot_kept and retired_resume)
        and not (only_rows is not None and (owed or gated))
        and not writes_replan_ids
    ):
        named = f"; gated: {', '.join(g.id for g in gated)}" if gated else ""
        if owed:
            named += f"; owed by the EM: {', '.join(o.id for o in owed)}"
        plan_held = [e for e in exclusions if e.get("reason") == "depends_on_plan"]
        if plan_held:
            named += "; waiting on another plan: " + ", ".join(
                f"{e['id']} ({e.get('detail') or ''})" for e in plan_held
            )
        already = {g.id for g in gated} | {o.id for o in owed} | {e["id"] for e in plan_held}
        left = [e for e in exclusions if e.get("id") not in already]
        done = [e for e in left if _is_closed_exclusion(e)]
        closed = [e for e in left if e not in done]
        if closed:
            named += "; excluded: " + ", ".join(
                f"{e['id']} ({e.get('reason')}: {e.get('detail') or ''})" for e in closed
            )
        if done:
            named += "; already closed: " + ", ".join(
                f"{e['id']} [{e.get('detail') or e.get('reason')}]" for e in done
            )
        seen = already | {e["id"] for e in left}
        resume_only = [line for line in resume_dropped if line.split(" ", 1)[0] not in seen]
        if resume_only:
            named += "; dropped by the resume set: " + ", ".join(resume_only)
        if blocking_drops:
            _record_staging_drops(record, run_id, [{"id": d["id"], "reason": d["reason"]} for d in blocking_drops])
        em_owed = None
        if owed and not (gated or plan_held or closed or blocking_drops):
            from coordinator_core.ops.dispatch_emit.em_owed_halt import owed_handover

            unsatisfied = {e["id"] for e in exclusions if e.get("predecessors_unsatisfied")}
            em_owed = owed_handover(
                plan_posix,
                [{**o.to_json(), "predecessors_unsatisfied": o.id in unsatisfied} for o in owed],
                raw_by_id,
            )
        refusal = AskStageError(
            f"the spine derives zero dispatchable rows{named}",
            em_owed=em_owed,
            owed_em_ids=[o.id for o in owed],
            plan_path=plan_posix,
            gated_rows=[
                {"id": g.id, "owner_repo": g.owner_repo}
                for g in gated
                if g.reason == "external_gate" and g.owner_repo
            ],
            criterion_blocking_drops=blocking_drops,
        )
        from coordinator_core.ops.dispatch_emit.memo_rows import memo_row_slug
        from coordinator_core.ops.dispatch_emit.spine_read import memo_close_route

        # Trap: AskStageError (ask_stage_blocks) has no constructor slot for this; the reply reads it by getattr.
        refusal.owed_memo_rows = [
            {"id": o.id, "route": memo_close_route(o.id, memo_row_slug(raw_by_id.get(o.id) or {}))}
            for o in owed
            if o.reason == "memo-send"
        ]
        raise refusal
    if blocking_drops:
        _record_staging_drops(record, run_id, [{"id": d["id"], "reason": d["reason"]} for d in blocking_drops])
        raise AskStageError(
            f"{CRITERION_UNREACHABLE_AT_STAGING}: {plan_posix} cannot reach its exit criterion; unstaged: "
            + ", ".join(
                f"{d['id']} ({d['reason']}; fire {d['predecessor_sizing'] or d['predecessor_plan'] or 'its predecessor'} first)"
                for d in blocking_drops
            ),
            plan_path=plan_posix,
            criterion_blocking_drops=blocking_drops,
        )

    with leg("context"):
        context = derive_plan_context(
            plan_text, fallback_title=plan_path.stem, repo_root=root.as_posix()
        )
        clauses = _discharge_clauses_for(plan_text, root, list(raw_by_id.values()))

    ask_file = record / ASK_TEXT_FILE
    ask_text = ask_file.read_text(encoding="utf-8") if ask_file.is_file() else None
    pm_block = pm_intent_block(run_sizing, ask_text)
    if pm_block:
        _write(record / PM_INTENT_FILE, pm_block)
    relayed_file = record / RELAYED_ASK_FILE
    relayed_text = relayed_file.read_text(encoding="utf-8") if relayed_file.is_file() else None
    relayed = relayed_ask_block(relayed_text)
    intent = pm_block + ("\n" if pm_block and relayed else "") + relayed
    if run_sizing_rel:
        # The gate bound it already; idempotent, and it folds in a revision queued since.
        try:
            bound_ledger = requirements_ledger.bind(
                root, run_id, run_sizing_rel, ask_text=ask_text, relayed_text=relayed_text,
                plan_rows=[
                    (rid, str(raw.get("title") or ""))
                    for rid, raw in raw_by_id.items()
                    if raw.get("disposition", "open") in _MINTED_DISPOSITIONS
                ],
            )
        except requirements_ledger.LedgerRefused as exc:
            raise AskStageError(f"requirements: {exc}") from exc
        run_sizing = _run_sizing(root, run_sizing_rel) or run_sizing
        revisions = revisions_block(root, run_id, bound_ledger)
        if revisions:
            intent = intent + ("\n" if intent else "") + revisions
        if sizing_rel:
            ledger_rows = xs_ledger_block(root, run_id, bound_ledger, intent)
            if ledger_rows:
                intent = intent + ("\n" if intent else "") + ledger_rows
    elif (record / requirements_ledger.LEDGER_VIEW_FILE).is_file():
        # No bind re-renders it, so an existing view would stay sized without pm-intent.md.
        requirements_ledger._write_view(root, record, run_id)
    stage_claimed: list[str] = []
    if plan_rel and not ledger_resume and _split is not None:
        owned_elsewhere = frozenset(
            str(x) for rid, raw in raw_by_id.items() if only_rows is not None and rid not in only_rows
            for x in raw.get("register_rows") or ()
        )
        stage_claimed = _settle_unclaimed_register_rows(
            root, plan_path, _split.fm_text, plan_posix, run_sizing_rel, run_sizing, owned_elsewhere,
        )
    em_block = em_brief_block(run_sizing, root, premise_ref(root, run_sizing_rel))
    if em_block:
        intent = intent + ("\n" if intent else "") + em_block
    widen_probes: dict = {}
    with leg("test_scope"):
        declared_source: list = []
        declared_targets = _declared_pytest_targets(plan_text, root, sizing=run_sizing, source=declared_source)
        test_targets, no_test_target = (
            (declared_targets, None) if declared_targets else _test_scope(waves, root, widen_probes)
        )
        reasons: dict[str, str] = dict.fromkeys(
            test_targets, f"declared-by-{declared_source[-1]}" if declared_targets else "locator-scope"
        )
        if not test_targets:
            named_targets = _ask_named_tests(ask_text, root)
            if named_targets:
                test_targets, no_test_target = named_targets, None
                reasons.update(dict.fromkeys(named_targets, "ask-named-test"))
        wave_test_targets = _wave_test_scopes(waves, root, widen_probes)
        exact_pin = _exact_pin_for_stage(
            root, run_id, _refire_prior(record, resume_snap),
            [*writes, *(w for raw in raw_by_id.values() for w in (raw.get("writes") or ()) if isinstance(w, str))],
        )
        exact_not_run: tuple[str, ...] = ()
        if exact_pin:
            from coordinator_core.ops.dispatch_emit import exact_tests as _exact

            derived = (*test_targets, *(t for v in wave_test_targets.values() for t in v))
            exact_not_run = tuple(_exact.narrow(exact_pin, derived)[1])
            wave_test_targets = {
                k: tuple(kept) for k, v in wave_test_targets.items() if (kept := _exact.narrow(exact_pin, v)[0])
            }
            test_targets, no_test_target = exact_pin, None

    after = {node.row.id: tuple(node.after) for node in dag_from_waves(waves, order=order).nodes}
    premise_ids = _premise_row_ids(raw_by_id)
    manifest_rows: list[ManifestRow] = []
    chunks: list[ChunkCommit] = []
    declared: list[str] = []
    review_only = _is_review_only(root, run_sizing_rel, review_only)
    launched_reports: list[tuple[str, str]] = []
    set_aside_found: dict = {}
    stranded: list = []
    stranded_read = False
    brief_sizes: dict[str, int] = {}
    row_families: dict[str, str] = {}
    kept_ids: set[str] = set()
    served_widen_rows: set[str] = set()
    refire_prior = _refire_prior(record, resume_snap)
    if refire_prior and refire_prior != run_id:
        try:
            from coordinator_core.ops.dispatch_emit import halt_refire

            returns_before = set(row_returns.read(record))
            inherited = halt_refire.inherit_predecessor_state(root, run_id, refire_prior)
            if not inherited.get("ok"):
                logging.getLogger(__name__).warning(
                    "run %s did not inherit from %s: %s", run_id, refire_prior, inherited.get("error")
                )
            else:
                _verify_inherited_done(
                    root, run_id, refire_prior, record, sorted(set(row_returns.read(record)) - returns_before), rows
                )
        except Exception:  # noqa: BLE001 -- the stage proceeds on its own record, but the lost inheritance is logged
            logging.getLogger(__name__).warning("run %s inheriting from %s failed", run_id, refire_prior, exc_info=True)
    refire_notes = _refire_notes(root, run_id, refire_prior) if refire_prior or ledger_resume else []
    fresh_rows: dict[str, tuple[tuple[str, ...], str]] = {}
    try:
        sizing_family = stage_family.resolve((run_sizing or {}).get("family"))
    except ValueError as exc:
        raise AskStageError(f"sizing {run_sizing_rel or ''}: {exc}") from exc
    binding = None
    try:
        binding = stage_family_binding.from_sizing(run_sizing)
        if binding is not None and (run_sizing or {}).get("family"):
            raise AskStageError(
                f"sizing {run_sizing_rel or ''} names both family and stage_families; keep one"
            )
    except (ValueError, stage_family_binding.BindingError) as exc:
        if isinstance(exc, AskStageError):
            raise
        raise AskStageError(f"sizing {run_sizing_rel or ''}: {exc}") from exc
    family_notes: list[str] = []
    unavailable_families: set[str] = set()
    family_inherited: dict[str, str] = {}
    if sizing_family == "claude" and binding is None:
        named, named_source, structured = _unnamed_family(root, run_sizing, ask_text, relayed_text, raw_by_id, refire_prior)
        if named and structured:
            sizing_family = named
            family_inherited = {"family": named, "source": named_source}
            family_notes.append(f"sizing {run_sizing_rel or ''} names no family; inherited {named!r} from {named_source}")
        elif named:
            family_notes.append(
                f"sizing {run_sizing_rel or ''} names no family but {named_source} names {named!r}; "
                f"staged as claude. Add `family: {named}` to the sizing to route it"
            )
    briefs_rel = _rel_dir(root, run_dir / "briefs")
    try:
        with os.scandir(run_dir / "briefs") as _listing:
            brief_links = frozenset(e.name for e in _listing if e.is_symlink())
    except OSError:
        brief_links = frozenset()
    lazy_briefs = sum(len(w) for w in waves) > LAZY_BRIEFS_ABOVE_ROWS
    deferred_briefs: list[str] = []

    def _put_brief(name: str, rel: str, text: str, wave_no: int) -> None:
        if lazy_briefs:
            # Byte-identical to json.dumps({"wave", "path", "text"}); the C string encoder skips the per-row encoder setup.
            deferred_briefs.append(
                f'{{"wave": {wave_no}, "path": {_json_ascii(rel)}, "text": {_json_ascii(text)}}}'
            )
        else:
            _write(run_dir / "briefs" / name, text)

    prior_fingerprint = None
    if refire_prior:
        from coordinator_core.ops.dispatch_emit import refire_unchanged

        try:
            prior_fingerprint = refire_unchanged.fingerprint(record_dir(root, refire_prior), root)
        except ValueError:
            prior_fingerprint = None
    from coordinator_core.ops.dispatch_emit import live_run_writes, resume_gate

    takeover_run = resume_gate.takeover_recorded(record)

    def _filters_held(r) -> bool:
        return isinstance(r.writes, list) and (takeover_run or _adopts_stranded(raw_by_id.get(r.id)))

    live_held_by_path = live_run_writes.live_held(
        root, session_id, (w for wave in waves for r in wave if _filters_held(r) for w in _declared_writes(r))
    )
    widen_dirs = [record]
    if refire_prior and refire_prior != run_id:
        try:
            widen_dirs.insert(0, record_dir(root, refire_prior))
        except ValueError:
            pass
    widen_authors, widen_external = widen_row_bindings(widen_dirs)
    with leg("briefs"):
        for wave_no, wave in enumerate(waves):
            for row in wave:
                if row.id in widen_authors and row.agent_type not in _JUDGE_ROW_TYPES():
                    row = row._replace(agent_type=widen_authors[row.id])
                if _filters_held(row):
                    kept_writes, peer_held = live_run_writes.without_held(row.writes, live_held_by_path)
                    if peer_held:
                        logging.getLogger(__name__).warning(
                            "row %s: left out of its declared writes, held by a live session: %s",
                            row.id, ", ".join(peer_held),
                        )
                        row = row._replace(writes=kept_writes)
                agent_type = _row_agent_type(row)
                row_family = "claude"
                role_family = ""
                default_pin = (
                    not row.agent_type or (row.agent_type == _EXECUTOR_AGENT_TYPE and row.id not in routes)
                )
                if sizing_family != "claude" and default_pin and agent_type == _EXECUTOR_AGENT_TYPE:
                    agent_type, row_family = stage_family.RUNNER_AGENT, sizing_family
                elif (
                    binding is not None
                    and row.stage_role
                    and default_pin
                    and agent_type == _EXECUTOR_AGENT_TYPE
                ):
                    bound = binding.roles.get(row.stage_role)
                    if bound is not None and bound != stage_family.FALLBACK:
                        agent_type, role_family = stage_family.RUNNER_AGENT, bound
                if agent_type == stage_family.RUNNER_AGENT and (row_family or role_family) != "claude":
                    held = row_family if row_family != "claude" else role_family
                    if held and family_availability.is_unavailable(held):
                        agent_type, row_family, role_family = _row_agent_type(row), "claude", ""
                        unavailable_families.add(held)
                        family_notes.append(
                            f"row {row.id}: family {held!r} is marked unavailable ({family_availability.MARKER_NAME}); "
                            "staged as claude"
                        )
                if row.agent_model and agent_type in _AGENT_MODELS:
                    row = row._replace(agent_model=None)  # a pinned type takes its pin; the override is dropped
                _model_opt(agent_type, row.agent_model)  # raises on bad model grammar of an unpinned override
                model = resolve_agent_model(agent_type, row.agent_model)
                brief_name = f"{row.id}.md"
                brief_rel = (
                    _rel(root, run_dir / "briefs" / brief_name)
                    if "/" in row.id or "\\" in row.id or brief_name in brief_links
                    else briefs_rel + brief_name
                )
                report_rel = _dispatch_report_path(plan_posix, row.id)
                kept_from = (
                    resume_snap.kept_run
                    if agent_type != REVIEWER_AGENT_TYPE
                    and _kept_row_holds(
                        root, resume_snap, row.id, report_rel, None if stranded_read else stranded,
                        run_id=run_id, found=set_aside_found,
                    )
                    else ""
                )
                # One read of the kept run's record serves every row: it asks git for HEAD's blobs.
                stranded_read = stranded_read or (resume_snap is not None and row.id in resume_snap.kept)
                if kept_from and refire_notes and _note_names_row(refire_notes, row.id, row.writes):
                    kept_from = ""
                if kept_from:
                    kept_ids.add(row.id)
                    if role_family or row_family != "claude":
                        agent_type, role_family, row_family = _EXECUTOR_AGENT_TYPE, "", "claude"
                        model = resolve_agent_model(agent_type, None)
                prior = None
                launches = not kept_from and not (review_only and agent_type != REVIEWER_AGENT_TYPE)
                # A fresh stat, not a listing: a report restored above must still be set aside.
                if launches and (root / report_rel).is_file():
                    prior = _prior_report_rel(root, report_rel)
                    launched_reports.append((row.id, report_rel))
                prior_line = ""
                if kept_from:
                    text = _kept_brief(kept_from)
                elif agent_type == REVIEWER_AGENT_TYPE:
                    text = _reviewer_brief(root, run_dir, row.id, raw_by_id.get(row.id) or {})
                else:
                    text = _row_prompt(row, plan_posix, context)
                    if xs_mint_stage:
                        row_head = _prompt_head(None, _is_verification_row(row)) + "\n\n"
                        if text.startswith(row_head):
                            text = text[len(row_head):]
                    text = text.replace(
                        _REPO_ANCHOR_LINE.format(root=_runtime_root_marker()),
                        _REPO_ANCHOR_LINE.format(root=shlex.quote(root.as_posix())),
                        1,
                    )
                    served_regs = (raw_by_id.get(row.id) or {}).get("register_rows") or ()
                    if ledger_resume and served_regs and run_sizing_rel:
                        served = served_rows_block(root, run_id, served_regs)
                        if served:
                            text = served + "\n" + text
                    if intent:
                        text = intent + "\n" + text
                    if row.id in clauses:
                        text = text.rstrip() + "\n\n" + clauses[row.id] + "\n"
                    row_notes = _notes_for_row(refire_notes, row.id, row.writes, raw_by_id)
                    if row_notes:
                        text = text.rstrip() + "\n\n" + _revise_notes_block(row_notes, run_id)
                    scratch_clause = scratch_delete.brief_clause(run_id, row.id, row.writes)
                    if scratch_clause:
                        text = text.rstrip() + "\n\n" + scratch_clause + "\n"
                    external_clause = external_scope_clause(widen_external.get(row.id, ()))
                    if external_clause:
                        text = text.rstrip() + "\n\n" + external_clause + "\n"
                    delete_clause = _declared_delete_brief_clause(run_id, row.id, _declared_writes(row))
                    if delete_clause:
                        text = text.rstrip() + "\n\n" + delete_clause + "\n"
                    if prior:
                        prior_line = _prior_report_line(prior)
                        text = text.rstrip() + "\n\n" + prior_line + "\n"
                    if row.id in premise_ids:
                        text = text.rstrip() + "\n\n" + PREMISE_RECORD_BRIEF_LINE + "\n"
                    for dep in after.get(row.id, ()):
                        if dep in kept_ids:
                            line = _persisted_return_line(root, resume_snap.kept_run, dep)
                            if line:
                                text = text.rstrip() + "\n\n" + line
                fallback_rel = fallback_agent = ""
                manifest_stage_role = row.stage_role
                routed_family = row_family if row_family != "claude" else role_family
                if routed_family and not kept_from:
                    fallback_name = f"{row.id}.fallback.md"
                    fallback_rel, fallback_agent = _rel(root, run_dir / "briefs" / fallback_name), _EXECUTOR_AGENT_TYPE
                    _put_brief(fallback_name, fallback_rel, text, wave_no)
                    if row_family != "claude":
                        fam_paths = [w for w in row.writes if isinstance(w, str)] if isinstance(row.writes, list) else []
                        manifest_stage_role = "write" if fam_paths else "other"
                        runner = stage_family.runner_brief(
                            row_family, manifest_stage_role, brief_rel,
                            stage_family.family_scratch_dir(row.id, run_id), fam_paths,
                        )
                    else:
                        runner = stage_family.runner_brief(
                            role_family, row.stage_role, brief_rel,
                            stage_family.family_scratch_dir(row.id, run_id),
                        )
                    text = runner + "\n" + text
                row_refusal, row_gate_sha = _row_ruling_judgement(
                    root, raw_by_id.get(row.id) or {}, sizing_rel,
                    source_path=plan_rel.replace(chr(92), "/") if plan_rel else None,
                    source_text=plan_text if plan_rel else None, row_id=row.id,
                )
                if row_refusal:
                    raise AskStageError(f"row {row.id}: {row_refusal}")
                if gate_hashes is not None and row_gate_sha:
                    gate_hashes[row.id] = row_gate_sha
                text = text.replace(stage_family.RUN_ID_TOKEN, run_id)
                _put_brief(brief_name, brief_rel, text, wave_no)
                brief_sizes[row.id] = len(text.encode("utf-8"))
                # Test discovery supplies verification targets; only the row defines edit and commit scope.
                paths = commit_pathspec_or_none([row]) or []
                declared.extend(paths)
                if not kept_from:
                    fresh_rows[row.id] = (tuple(paths), text.replace(prior_line, "") if prior_line else text)
                if ledger_resume and agent_type != REVIEWER_AGENT_TYPE and (raw_by_id.get(row.id) or {}).get("register_rows"):
                    from coordinator_core.ops.dispatch_emit import in_run_widen

                    in_run_widen.record_widens(run_dir, [{"row": row.id, "path": p} for p in paths])
                    served_widen_rows.add(row.id)
                row_families[row.id] = row_family if row_family != "claude" else (role_family or "claude")
                manifest_rows.append(
                    ManifestRow(
                        id=row.id,
                        agent_type=agent_type,
                        model=model,
                        effort=row.effort,
                        brief_path=brief_rel,
                        writes=tuple(paths),
                        wave=wave_no,
                        deps=after.get(row.id, ()),
                        route=routes[row.id].to_json() if row.id in routes else None,
                        route_source=_route_source(
                            row.id, routes, raw_by_id, row_family != "claude" or bool(role_family)
                        ),
                        register_rows=tuple(str(r) for r in (raw_by_id.get(row.id) or {}).get("register_rows") or ()),
                        kept_from=kept_from,
                        adopts_stranded=_adopts_stranded(raw_by_id.get(row.id)),
                        family=routed_family if fallback_rel else "",
                        stage_role=manifest_stage_role if fallback_rel else "",
                        fallback_brief_path=fallback_rel,
                        fallback_agent_type=fallback_agent,
                        writes_under=tuple(row.writes_under),
                    )
                )
                chunks.append(
                    ChunkCommit(
                        id=row.id,
                        title=row.title,
                        paths=tuple(paths),
                        prefixes=tuple(row.writes_under),
                        report=_dispatch_report_path(plan_posix, row.id),
                    )
                )

    if not sizing_rel:
        _refuse_empty_merge_rows(root, run_sizing, run_sizing_rel, manifest_rows)

    if deferred_briefs:
        _write(run_dir / BRIEFS_BATCH_FILE, "\n".join(deferred_briefs) + "\n")
    if refire_prior:
        from coordinator_core.ops.dispatch_emit import refire_unchanged

        try:
            unchanged = refire_unchanged.check(
                root, record_dir(root, refire_prior), run_id, fresh_rows, prior_fingerprint
            )
        except ValueError:
            unchanged = None
        if unchanged:
            raise AskStageError(unchanged)

    report_family = "claude" if sizing_family in unavailable_families else sizing_family
    unbound = _unbound_family_refusal(run_sizing_rel, report_family, row_families, bool(family_inherited))
    if unbound:
        raise AskStageError(unbound)
    if family_report is not None:
        family_report.update(_family_routing_report(report_family, row_families))
        if family_inherited:
            family_report["family_inherited"] = family_inherited
        if family_notes:
            family_report["warnings"] = [*family_notes, *family_report.get("warnings", ())]
        _report_interpreter_pin_defect(
            root,
            family_report,
            [
                r["owner_root"]
                for r in _engine_rows(root, plan_path, raw_by_id, gated, run_sizing, sibling_roots)
                if r.get("owner_root")
            ],
        )
    manifest_rows, row_groups = _group_rows(manifest_rows, brief_sizes, raw_by_id)
    owed, draft_rows = _memo_draft_steps(root, run_dir, owed, raw_by_id, intent, manifest_rows, classify_receiver)
    manifest_rows.extend(draft_rows)
    fanout = FanoutCost(
        units=len(manifest_rows),
        agents=len(row_groups) + len(draft_rows),
        basis="exact",
        groups=(*row_groups, *((r.id,) for r in draft_rows)),
    )

    held_ids: tuple[str, ...] = ()
    if ledger_resume:
        held_ids = derive_held_ids(
            raw_by_id,
            _recorded_manifest(record),
            [r.id for r in manifest_rows],
            tuple(resume_snap.not_to_run) if resume_snap else (),
        )
    granted_slots = frozenset(slot_granted) if slot_granted is not None else _slot_granted_ids(run_id, session_id, raw_by_id)
    dropped_rows: tuple[dict[str, str], ...] = ()
    if only_rows is not None:
        dropped_rows = _unstaged_row_reasons(
            root=root,
            ran_premises=ran_premises,
            raw_by_id=raw_by_id,
            parse_exclusions=parse.exclusions,
            staged={r.id for r in manifest_rows},
            reported={
                *(o.id for o in owed),
                *(g.id for g in gated),
                *retired_resume,
                *(str(s.get("id")) for s in slot_withheld_rows(raw_by_id, granted_slots)),
                *(str(c.get("id")) for c in memo_close),
                *held_ids,
                *(h[0] for h in (resume_snap.held if resume_snap else ())),
            },
            resume_snap=resume_snap,
            plan_posix=plan_posix,
            record=record,
            run_id=run_id,
            exact_rows=exact_rows,
        )

    closed_ids = {str(e.get("id")) for e in parse.exclusions if _is_closed_exclusion(e)}
    closed_ids.update(r.id for r in dropped_landed)
    remaining_rows = _remaining_rows(
        raw_by_id=raw_by_id,
        rows=rows,
        staged={r.id for r in manifest_rows},
        landed=closed_ids,
        parse_exclusions=parse.exclusions,
        gated=gated,
        owed=owed,
        slot_withheld=slot_withheld_rows(raw_by_id, granted_slots),
        memo_close=memo_close,
        retired=retired_resume,
        held_ids=held_ids,
        dropped_rows=dropped_rows,
        ran_premises=ran_premises,
        unhonoured_order=unhonoured_order,
        plan_posix=plan_posix,
    )

    docs = doc_writes(run_id, run_sizing)
    with leg("overlap"):
        submission = _park_on_submission_blockers(root, run_id, run_sizing, [*declared, *docs])
        if submission is not None:
            raise StageWaiting(
                f"{STAGE_WAIT_PARKED}: sequenced after {', '.join(submission['blockers'])}"
                f"{_park_activity_note(submission)}; parked until they end.",
                submission,
            )
        from coordinator_core.ops.dispatch_emit import live_run_writes, run_withhold

        withheld = run_withhold.read([record, *([record_dir(root, refire_prior)] if refire_prior else [])])
        reclaimed: list = []
        sink_token = _RECLAIM_SINK.set(reclaimed)
        try:
            waiting = _refuse_live_write_overlap(
                root,
                run_id,
                live_run_writes.without_withheld(
                    live_run_writes.file_claims(root, [*declared, *docs, *(w for r in draft_rows for w in _declared_writes(r))]),
                    withheld,
                ),
            )
        finally:
            _RECLAIM_SINK.reset(sink_token)
        if reclaimed and family_report is not None:
            family_report["reclaimed"] = reclaimed
    if waiting is not None:
        raise StageWaiting(
            f"{STAGE_WAIT_PARKED}: writes overlap live run {', '.join(waiting['blockers'])}"
            f"{_park_activity_note(waiting)}{waiting.get('overlap_note') or ''}; parked until it lands or is released; "
            f"a blocker with old last activity known dead: {release_remedy(waiting['blockers'])}.",
            waiting,
        )
    # The docs stage writes only these; terminal_commit holds them to the chunk test code rows get.
    chunks.append(ChunkCommit(id=DOCS_CHUNK_ID, title="run docs", paths=docs))
    kept_review, repinned_plan = _kept_review_paths(root, run_id, record, resume_snap, declared, plan_posix)
    if kept_review:
        chunks.append(ChunkCommit(id=KEPT_REVIEW_CHUNK_ID, title="kept post-checkpoint hunks", paths=kept_review))
    carried_sizing = sizing_rel or commit_sizing_rel
    if carried_sizing:
        # The run flips the sizing to routed and links its plan; no row declares it.
        chunks.append(
            ChunkCommit(id=SIZING_CHUNK_ID, title="sizing record", paths=(carried_sizing,))
        )

    branch = head_branch(root)
    marker = render_marker(
        CommitRequest(
            chunks=tuple(chunks),
            deliverable_id=_plan_deliverable_id(plan_text),
            repo_root=root.as_posix(),
            plan_path=plan_posix,
            expected_branch=None if branch in (None, "HEAD") else branch,
        )
    )
    marker_path = run_dir / "commit-request.txt"
    _write(marker_path, f"{marker}\n" if marker else "")

    review_paths = [*declared, *kept_review]
    if served_widen_rows:
        from coordinator_core.ops.dispatch_emit import in_run_widen

        widened = in_run_widen.widened_by_row(run_dir)
        review_paths.extend(
            p for rid in sorted(served_widen_rows) for p in widened.get(rid, ()) if p not in review_paths
        )
    if only_rows is not None and not ledger_resume:
        # Twin of emit.py prior_landed_rows -> prior_surface. Trap: the review base is the halted
        # run's base, so a dropped row landed before that base adds no hunk.
        for row in dropped_landed:
            review_paths.extend(_widen_with_existing_tests(commit_pathspec_or_none([row]) or [], root, widen_probes))

    register_rows = [
        r for r in ((run_sizing or {}).get("requirement_register") or {}).get("rows") or [] if isinstance(r, Mapping)
    ]
    ledger_item_ids, withheld_ids = requirements_ledger.ledger_ids(register_rows)
    if stage_claimed:
        # Rows the stage claimed with no serving plan row are left to `workflow.late_rows`, which the
        # in-run late re-plan leg reads: the leg plans and executes them before verify.
        from coordinator_core.ops import requirement_register as rr

        served = rr.spine_claimants(raw_by_id.values())
        ledger_item_ids = tuple(i for i in ledger_item_ids if i in served or i not in stage_claimed)
    review_declared = _reviewable(_dedupe_preserve_order(review_paths), root)
    if repinned_plan:
        review_declared = (*review_declared, plan_posix)
    review_code = review_floor.code_paths(review_declared)
    if ledger_resume and only_rows is not None:
        # A resume's landed rows stay out of the declared set but still owe the review floor.
        review_code = _dedupe_preserve_order(
            [*review_code, *review_floor.code_paths(commit_pathspec_or_none(dropped_landed) or [])]
        )
        if not test_targets and dropped_landed and not exact_pin:
            # invariant: a resume whose rows all delivered (withheld own delta) still measures their files' tests.
            own_scope, _ = _test_scope([list(dropped_landed)], root, widen_probes)
            if own_scope:
                test_targets, no_test_target = own_scope, None
                reasons.update(dict.fromkeys(own_scope, "resume-own-scope"))
    if exact_pin:
        # invariant: the list wins over the run's own new tests; one it omits is reported, never run.
        omitted = tuple(
            p for p in dict.fromkeys((*declared, *review_code))
            if isinstance(p, str) and _is_test_file(PurePosixPath(p)) and not _exact.covers(exact_pin, p)
        )
        exact_not_run = tuple(dict.fromkeys((*exact_not_run, *omitted)))
    elif declared_targets:
        # invariant: declared targets narrow the locator's scope but never drop a test file the run writes or reviews.
        have = {t.split("::", 1)[0] for t in test_targets}
        extra = tuple(
            dict.fromkeys(
                p for p in (*declared, *review_code)
                if isinstance(p, str) and _is_test_file(PurePosixPath(p)) and p not in have
            )
        )
        test_targets = (*test_targets, *extra)
        for path in extra:
            reasons.setdefault(path, "run-writes-test-file")
    from coordinator_core.ops.dispatch_emit import run_test_targets

    supplied_dirs = [record, *([record_dir(root, refire_prior)] if refire_prior else [])]
    merged_targets = run_test_targets.merge(test_targets, supplied_dirs)
    if merged_targets != tuple(test_targets):
        reasons.update({t: "revise-supplied" for t in merged_targets if t not in reasons})
        test_targets, no_test_target = merged_targets, None
    from coordinator_core.ops.plan_tasks_mutate import read_em_discharges

    em_owed = em_owed_test_criterion(list(raw_by_id.values()), declared, read_em_discharges(plan_path))
    if em_owed:
        test_targets = tuple(t for t in test_targets if not _is_cpp_target(t))
        declared_targets = tuple(t for t in declared_targets if not _is_cpp_target(t))
        wave_test_targets = {
            k: v for k, v in ((k, tuple(t for t in v if not _is_cpp_target(t))) for k, v in wave_test_targets.items()) if v
        }
        if test_targets:
            em_owed = None
    unauthored = _unauthored_tests(
        root, raw_by_id, [r.id for r in manifest_rows], remaining_rows,
        [*test_targets, *(t for v in wave_test_targets.values() for t in v)],
    )
    if unauthored:
        absent = {u["path"] for u in unauthored}
        test_targets = tuple(t for t in test_targets if t.split("::", 1)[0] not in absent)
        declared_targets = tuple(t for t in declared_targets if t.split("::", 1)[0] not in absent)
        wave_test_targets = {
            k: v for k, v in (
                (k, tuple(t for t in v if t.split("::", 1)[0] not in absent)) for k, v in wave_test_targets.items()
            ) if v
        }
        no_test_target = {
            "reason": "selected test file(s) not yet authored: " + ", ".join(sorted(absent)),
            "unmapped_paths": [], "testable_omissions": [], "unauthored_tests": unauthored,
        }
    with leg("baseline"):
        write_baseline = _stage_write_baseline(
            root, manifest_rows, record, run_sizing_rel, preimages=preimages, notes=baseline_notes
        )
        if baseline_notes and family_report is not None:
            family_report["warnings"] = [*family_report.get("warnings", ()), *dict.fromkeys(baseline_notes)]
        overrun = requirements_ledger.ask_load_overrun(root, run_id) if family_report is not None else None
        if overrun:
            family_report["warnings"] = [*family_report.get("warnings", ()), overrun]
        if stranded and family_report is not None:
            family_report["warnings"] = [
                *family_report.get("warnings", ()),
                *(
                    f"{hit['path']}: run {hit['run']}'s version is not in HEAD, though files it changed together with it are; "
                    + ("the working tree still holds it" if hit["reason"] == "unlanded" else "the working tree does not hold it either")
                    for hit in stranded
                ),
            ]
        foreign_at_baseline = _stage_foreign_at_baseline(root, record, write_baseline)
        session_adopted: list[str] = []
        if session_id and foreign_at_baseline and not _stage_inherits_baseline(root, record):
            from coordinator_core.ops.dispatch_emit import session_adopt

            session_adopted = session_adopt.session_owned(root, session_id, foreign_at_baseline)
            if session_adopted:
                write_baseline = {p: v for p, v in write_baseline.items() if p not in session_adopted}
                foreign_at_baseline = {p: v for p, v in foreign_at_baseline.items() if p not in session_adopted}
        from coordinator_core.ops.dispatch_emit import adopted_draft

        # A draft the ask itself names is the run's own work; unrecorded, the landing refuses its lines.
        draft = adopted_draft.unchanged_paths(root, run_id)
        adopted = [
            *_file_writes(root, [r for r in manifest_rows if r.adopts_stranded]), *session_adopted,
            *(p for p in (_file_writes(root, manifest_rows) if draft else ()) if p in draft),
        ]
        if adopted or _stage_inherits_baseline(root, record):
            from coordinator_core.ops.dispatch_emit import hand_edit_record

            hand_edit_record.record_adopted(root, run_id, adopted, run_sizing_rel)
        folders = [f for r in manifest_rows for f in r.writes_under]
        if folders:
            from coordinator_core.ops.dispatch_emit import hand_edit_record

            hand_edit_record.record_folders(root, run_id, folders)
    manifest = StageManifest(
        run_dir=_rel(root, run_dir),
        rows=tuple(manifest_rows),
        review_declared_paths=review_declared,
        review_code_paths=tuple(review_code),
        marker_path=_rel(root, marker_path),
        plan_id=_plan_id(plan_text),
        gated=tuple(gated),
        owed=tuple(owed),
        engine_rows=_engine_rows(root, plan_path, raw_by_id, gated, run_sizing, sibling_roots),
        test_targets=test_targets,
        declared_test_targets=tuple(declared_targets),
        no_test_target=no_test_target,
        em_owed_test_criterion=em_owed,
        wave_test_targets=wave_test_targets,
        fanout=fanout.meta_dict(),
        doc_writes=docs,
        rulable_ids=without_held_rows(rulable_ids(register_rows), held_ids, raw_by_id),
        ledger_item_ids=ledger_item_ids,
        withheld_ids=withheld_ids,
        retired_resume_rows=retired_resume,
        dropped_writes=(
            *({"path": p, "sentence": s} for p, s in excluded.items()),
            *write_conflicts,
            *({"path": p, "sentence": MERGE_HELD_REASON} for p in merge_held),
        ),
        write_baseline=write_baseline,
        foreign_at_baseline=foreign_at_baseline,
        session_adopted=tuple(session_adopted),
        slot_withheld=tuple(slot_withheld_rows(raw_by_id, granted_slots)),
        memo_close=memo_close if not manifest_rows else (),
        held_ids=held_ids,
        dropped_rows=dropped_rows,
        applied_order=tuple(applied_order),
        unhonoured_order=tuple(unhonoured_order),
        remaining_rows=remaining_rows,
        exact_tests=exact_pin,
        exact_tests_not_run=exact_not_run,
    )
    if target_reasons is not None:
        target_reasons.update({t: reasons[t] for t in test_targets if t in reasons})
    if dropped_rows:
        _record_staging_drops(record, run_id, dropped_rows)
    # Work-entry state, after every stage-owned write and before the manifest is published: the view
    # work delivery is compared against beside the pre-stage baseline, so a path the stage itself
    # created (a null baseline) supplies zero worker credit until a worker actually changes it.
    write_entry_baseline = {p: _write_baseline.fingerprint(root, p) for p in write_baseline}
    with leg("manifest"):
        payload = manifest_payload(root, manifest, run_id, write_entry_baseline=write_entry_baseline)
        if prime_review:
            payload["prime_review"] = dict(prime_review)
        fence = None if exact_rows else _carried_fence(record)
        if fence is not None:
            payload[FENCE_KEY] = fence
        not_run_ids = {
            r.id for r in manifest_rows
            if r.kept_from or (review_only and r.agent_type != REVIEWER_AGENT_TYPE)
        }
        renamed: list = []
        not_run_before: Optional[Collection[str]] = None
        try:
            # Below every refusal, so a refused stage moves no report.
            renamed = _set_aside_reports_for_launch(root, record, launched_reports)
            if not_run_ids or (record / set_aside_reports.FILE).is_file():
                not_run_before = set_aside_reports.not_run(record)
                set_aside_reports.mark_not_run(record, not_run_ids)
            _restore_not_run(
                root,
                _set_aside_lineage(root, run_id, resume_snap.kept_run if resume_snap else ""),
                {c.id: c.report for c in chunks if c.id in not_run_ids and c.report},
                set_aside_found,
                {r.id for r in manifest_rows if r.kept_from},
            )
            if set_aside_found:
                payload[SET_ASIDE_REPORTS_KEY] = list(set_aside_found.values())
            reply_sidecar.write_reply(root, record / "manifest.json", payload)
        except set_aside_reports.SetAsideUnreadable as exc:
            _undo_set_aside(renamed)
            _undo_not_run(record, not_run_before)
            raise AskStageError(str(exc)) from exc
        except BaseException:
            _undo_set_aside(renamed)
            _undo_not_run(record, not_run_before)
            raise
        if set_aside_problems is not None:
            set_aside_problems.extend(set_aside_found.values())
    from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot

    with leg("dirt_snapshot"):
        stage_dirt_snapshot.write_snapshot(root, record)
    from coordinator_core.ops.dispatch_emit import live_run_writes

    with leg("live_index"):
        live_run_writes.index_stage(root, run_id, payload, time.time())
    from coordinator_core.ops.dispatch_emit import halted_withheld_index

    try:
        halted_withheld_index.record_declared(
            root, run_id, live_run_writes.manifest_footprint(payload), sizing_rel=run_sizing_rel
        )
    except (OSError, ValueError):
        pass
    stamp_run_stage(root, run_id, "staged", steps_planned=len(manifest_rows))
    if run_sizing_rel:
        _retire_minted_shells(root, run_id, run_sizing_rel)
        if session_id:
            import sys

            from coordinator_core.ops.sizing_intake import supersede_stale_session_mints

            _, stale_warnings = supersede_stale_session_mints(
                session_id, run_sizing_rel, root, reason="staged sizing"
            )
            for warning in stale_warnings:
                print(f"advisory: {warning}", file=sys.stderr)
    if session_id:
        # Confined reviewers' Edits are admitted only for review-targets.txt
        # paths; the plan route registers them at compose time, the ask route
        # only learns them here. The staged plan is admitted too: reviewers are
        # solicited to edit it, yet `_reviewable` drops plan paths.
        admitted = list(manifest.review_declared_paths)
        if plan_rel and plan_posix not in admitted:
            admitted.append(plan_posix)
        try:
            targets_add(root, session_id, admitted)
        except LedgerError:
            pass
    return manifest


def _retire_minted_shells(root: Path, run_id: str, sizing_rel: str) -> list[str]:
    """Retire each older `ask-*` run of `sizing_rel` still at stage `minted` as superseded by `run_id`
    (`halted_run.mark_shell_superseded`): one sizing maps to one live run id, and the minted reaper must not
    halt a shell whose work continues here. Candidates are the live tokens and live-run index rows only,
    never a scan of the record root. Returns the retired ids; never raises (the stage already succeeded)."""
    from datetime import datetime, timezone

    retired: list[str] = []
    try:
        from coordinator_core.ops.dispatch_emit import halted_run, live_run_index, live_run_writes, run_token

        stem = PurePosixPath(sizing_rel.replace("\\", "/")).stem
        candidates = {r.get("run_id"): r.get("sizing_rel") for r in run_token.held_records(root)}
        rows = live_run_index.read(root, 150.0)
        for rid in rows if isinstance(rows, dict) else ():
            candidates.setdefault(rid, None)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        for rid, token_sizing in sorted(candidates.items(), key=lambda kv: str(kv[0])):
            if (
                not isinstance(rid, str) or not rid.startswith("ask-") or rid == run_id or not safe_id(rid)
                or halted_run._run_stamp(rid) >= halted_run._run_stamp(run_id)
            ):
                continue
            bound = halted_run.bound_sizing_rel(root, rid) or (token_sizing if isinstance(token_sizing, str) else "")
            if not bound or PurePosixPath(bound.replace("\\", "/")).stem != stem:
                continue
            if not halted_run.mark_shell_superseded(record_dir(root, rid), successor=run_id, sizing_rel=sizing_rel, at=now):
                continue
            if run_token._read_rec(root, rid, claimed=True) is None:
                run_token.discard(root, rid)
            live_run_writes.index_remove(root, rid)
            retired.append(rid)
    except Exception as exc:  # noqa: BLE001
        import sys

        print(f"advisory: minted shells of {sizing_rel} not retired by {run_id}: {type(exc).__name__}: {exc}", file=sys.stderr)
    return retired


CRITERION_UNREACHABLE_AT_STAGING = "CRITERION-UNREACHABLE-AT-STAGING"

_OUTSIDE_CREDIT_RE = re.compile(re.escape(OUTSIDE_CREDIT_REASON).replace(re.escape("{sha}"), r"(\S+)"))
_PREDECESSOR_PLAN_RE = re.compile(r"depends_on_plan (\S+\.md)\b")


def _criterion_blocking_drops(root: Path, exclusions: Sequence[Mapping]) -> list[dict]:
    """`{id, reason, predecessor_plan, predecessor_sizing}` for each row held on an uncoded
    predecessor plan (`depends_on_plan`) or transitively behind one. `exclusions` is the post-
    `only_rows` set, so a caller's narrowing never reaches here. One frontmatter read per distinct plan."""
    roots = {str(e.get("id")): e for e in exclusions if e.get("reason") == "depends_on_plan"}
    if not roots:
        return []
    sizing_by_plan: dict[str, Optional[str]] = {}

    def _plan_and_sizing(root_entry: Mapping) -> tuple[str, Optional[str]]:
        m = _PREDECESSOR_PLAN_RE.search(str(root_entry.get("detail") or ""))
        rel = m.group(1) if m else ""
        if rel and rel not in sizing_by_plan:
            from coordinator_core.ops.dispatch_emit.predecessor_run import plan_sizing_object

            sizing_by_plan[rel] = plan_sizing_object(root, rel)
        return rel, (sizing_by_plan.get(rel) if rel else None)

    out: list[dict] = []
    for e in exclusions:
        rid = str(e.get("id"))
        if rid in roots:
            root_entry, reason = e, str(e.get("detail") or "depends_on_plan")
        elif e.get("reason") == "withheld_by_held_dependency" and str(e.get("root")) in roots:
            root_entry = roots[str(e["root"])]
            reason = f"withheld behind {e['root']}: {root_entry.get('detail') or 'depends_on_plan'}"
        else:
            continue
        plan, sizing = _plan_and_sizing(root_entry)
        out.append({"id": rid, "reason": reason, "predecessor_plan": plan, "predecessor_sizing": sizing})
    return out


def _park_on_predecessor_runs(
    root: Path,
    run_id: str,
    blocking_drops: Sequence[Mapping],
    sizing: Optional[Mapping],
    rows: Sequence,
) -> Optional[StageWaiting]:
    """The `StageWaiting` (its `stage_wait` record parked on `run_landed` of each live or parked
    predecessor run, or of `spool:<id>` for a predecessor whose ask is queued with no run yet) when a
    `blocking_drops` entry's predecessor plan has such a run or ask; None when none does, so a predecessor
    with neither keeps the drop and refusal. This run's own record and own spool entry never match."""
    from coordinator_core.ops.dispatch_emit import predecessor_run, stage_wait

    if not blocking_drops:
        return None
    held = [r for r in (_held_token_records(root) or []) if r.get("run_id") != run_id]
    waits: dict[str, list[Mapping]] = {}
    plans: dict[str, str] = {}
    for drop in blocking_drops:
        plan = drop.get("predecessor_plan") or ""
        pred = None
        if plan:
            pred = predecessor_run.live_predecessor_run(root, plan, held) or predecessor_run.queued_predecessor_ask(
                root, plan, exclude_run_id=run_id
            )
        if pred and pred != run_id:
            waits.setdefault(pred, []).append(drop)
            plans[pred] = plan
    if not waits:
        return None
    writes = [*doc_writes(run_id, sizing), *(w for r in rows for w in _declared_writes(r))]
    record = _renew_park(
        root, run_id, [{"kind": "run_landed", "ref": pred} for pred in sorted(waits)], writes,
        stage_wait.read(root, run_id),
        last_activity=_blockers_last_activity(root, [p for p in waits if not p.startswith("spool:")]),
        reason="depends-on-plan",
    )
    if record is None:
        return None
    named = "; ".join(
        f"rows {', '.join(str(d['id']) for d in waits[pred])} wait on {pred} (depends_on_plan {plans[pred]})"
        for pred in sorted(waits)
    )
    return StageWaiting(
        f"{STAGE_WAIT_PARKED}: {named}{_park_activity_note(record)}; parked until it lands.", record
    )


def _remaining_rows(
    *,
    raw_by_id: Mapping[str, Mapping],
    rows: Sequence,
    staged: set,
    landed: set,
    parse_exclusions: Sequence[Mapping],
    gated: Sequence,
    owed: Sequence,
    slot_withheld: Sequence[Mapping],
    memo_close: Sequence[Mapping],
    retired: Sequence[str],
    held_ids: Sequence[str],
    dropped_rows: Sequence[Mapping],
    ran_premises: Mapping[str, str],
    unhonoured_order: Sequence[Mapping],
    plan_posix: str,
) -> tuple[dict[str, str], ...]:
    """`{id, reason, detail}` for each plan row that is neither staged nor finished, from the sources
    stage already holds. Refuses UNEXPLAINED-REMAINING-ROW naming any with no reason, so a stage
    never ships short of a row without saying why. `landed` ids and closed dispositions are finished."""
    from coordinator_core.ops.dispatch_emit.spine_read import UNDECLARED

    by_id = {r.id: r for r in rows}
    held = _compute_held_out(list(rows), _predecessors(list(rows))) if rows else {}
    reasons: dict[str, tuple[str, str]] = {}

    def _note(rid: object, reason: str, detail: str = "") -> None:
        reasons.setdefault(str(rid), (reason, detail))

    for g in gated:
        _note(g.id, "gated", f"{g.reason}: {g.gate}")
    for o in owed:
        _note(
            o.id,
            WRITES_UNDECLARED_AT_DISPATCH if o.reason == WRITES_UNDECLARED_AT_DISPATCH else "owed",
            f"{o.reason}: {o.detail}" if o.detail else str(o.reason),
        )
    for e in parse_exclusions:
        reason = str(e.get("reason") or "")
        if reason and not _is_closed_exclusion(e):
            detail = e.get("detail")
            _note(e.get("id"), reason if reason == "depends_on_plan" else "excluded", f"{reason}: {detail}" if detail else reason)
    for s in slot_withheld:
        _note(s.get("id"), "slot-withheld", "needs_slot row waits on a slot")
    for c in memo_close:
        _note(c.get("id"), "memo-close", "closed by the memo send")
    for rid in retired:
        _note(rid, "retired", "retired by the resume")
    for rid in held_ids:
        _note(rid, "held", "held behind an unfinished row")
    for d in dropped_rows:
        _note(d.get("id"), "dropped", str(d.get("reason") or ""))
    for rid, report in ran_premises.items():
        _note(rid, "premise-ran", f"premise already ran in a prior leg ({report})")
    for rid, why in held.items():
        _note(rid, "blocked_by", why)
    for rid, row in by_id.items():
        if row.writes is UNDECLARED:
            _note(rid, "missing_writes", "the row declares no writes")
    ordered = {str(u.get("id")): str(u.get("reason") or "") for u in unhonoured_order}
    for rid, why in ordered.items():
        _note(rid, "unhonoured_order", why)

    out: list[dict[str, str]] = []
    unexplained: list[str] = []
    for rid, raw in raw_by_id.items():
        if rid in staged or rid in landed:
            continue
        if (with_canonical_disposition(raw) or {}).get("disposition") in NON_DISPATCHABLE_DISPOSITIONS:
            continue
        if rid not in reasons:
            unexplained.append(rid)
            continue
        reason, detail = reasons[rid]
        if rid in ordered and reason != "unhonoured_order":
            detail = f"{detail}; ordered but not honoured: {ordered[rid]}".lstrip("; ")
        out.append({"id": rid, "reason": reason, "detail": detail})
    if unexplained:
        raise AskStageError(
            f"UNEXPLAINED-REMAINING-ROW: {plan_posix} leaves {sorted(unexplained)} out of every wave with no "
            "reason (not gated, owed, excluded, held, missing writes or unhonoured order); "
            "the stage is not emitted short",
            plan_path=plan_posix,
        )
    return tuple(out)


def _unstaged_row_reasons(
    *,
    root: Path,
    ran_premises: Mapping[str, str],
    raw_by_id: Mapping[str, Mapping],
    parse_exclusions: Sequence[Mapping],
    staged: set,
    reported: set,
    resume_snap: Optional[resume_snapshot.Snapshot],
    plan_posix: str,
    record: Optional[Path] = None,
    run_id: str = "",
    exact_rows: bool = False,
) -> tuple[dict[str, str], ...]:
    """`{id, reason}` for each unfinished spine row a refire neither staged nor reports under a
    manifest category. Refuses ROWS-DROPPED-WITHOUT-REASON, naming the rows, when one has no reason:
    the snapshot's, the exclusion's, a PARTIAL return red only on ruled pre_existing tests (needs
    `record` and `run_id`), or (no snapshot, or `exact_rows`) the caller's exact `only_rows`."""
    excl = {str(e.get("id")): e for e in parse_exclusions}
    dropped: list[dict[str, str]] = []
    unreasoned: list[str] = []
    for rid, raw in raw_by_id.items():
        disposition = (with_canonical_disposition(raw) or {}).get("disposition")
        if disposition in NON_DISPATCHABLE_DISPOSITIONS or rid in staged or rid in reported:
            continue
        reason = (resume_snap.reasons.get(rid) if resume_snap else None) or ""
        if not reason and rid in excl:
            e = excl[rid]
            reason = " ".join(str(x) for x in (e.get("reason"), e.get("detail")) if x)
        if not reason and rid in ran_premises:
            reason = f"premise already ran in a prior leg ({ran_premises[rid]}); not re-run"
        if not reason:
            reason = _held_behind_reason(raw, raw_by_id, resume_snap)
        if not reason and (resume_snap is None or exact_rows):
            reason = "outside the caller's only_rows"
        if not reason and record is not None:
            reason = _accepted_partial_reason(root, run_id, rid)
        if not reason and record is not None:
            reason = _engine_row_done_reason(root, record, resume_snap, raw, rid)
        if not reason and record is not None:
            reason = _done_unlanded_reason(root, record, resume_snap, raw, rid)
        if not reason and record is not None:
            reason = _done_reply_reason(root, record, resume_snap, run_id, rid)
        if not reason and record is not None:
            reason = _ruled_pre_existing_reason(root, record, resume_snap, run_id, rid)
        if reason:
            dropped.append({"id": rid, "reason": reason})
        else:
            unreasoned.append(rid)
    if unreasoned:
        ids = sorted(unreasoned)
        raise AskStageError(
            f"{ROWS_DROPPED_WITHOUT_REASON}: refire of {plan_posix} leaves unfinished row(s) "
            f"{ids} unstaged with no recorded reason; stage them with "
            f"`coordinator-invoke workflow.revise '{json.dumps({'run_id': run_id or '<run>', 'order_rows': ids})}'`, "
            "or, for a row landed elsewhere, record it with workflow.revise credit_chunks "
            "(a list of {chunk, evidence}), then refire",
            plan_path=plan_posix,
        )
    return tuple(dropped)


_ENGINE_ROW_LINEAGE_HOPS = 8


def _accepted_partial_reason(root: Path, run_id: str, rid: str) -> str:
    """The carry-forward reason for a row an EM accepted as partial in `run_id`'s `resumed_from` chain (`workflow.revise accept_partial`), else "".

    A recorded acceptance is a disposition: the row is not an unfinished row a later stage must be ordered to re-run."""
    if not run_id:
        return ""
    from coordinator_core.ops.dispatch_emit import run_accept_partial

    try:
        why = run_accept_partial.read_chain(root, run_id).get(rid)
    except (OSError, ValueError):
        return ""
    return f"accepted as partial ({why}); carried forward" if why else ""


def _engine_row_created(raw: Mapping, rid: str) -> bool:
    """True for a row the engine minted: a widen row (`ENGINE_WIDEN_MARKER` body) or a `scope-` row."""
    body = raw.get("body")
    return rid.startswith("scope-") or (isinstance(body, str) and body.lstrip().startswith(requirements_ledger.ENGINE_WIDEN_MARKER))


def _engine_row_done_reason(
    root: Path, record: Path, snap: Optional[resume_snapshot.Snapshot], raw: Mapping, rid: str
) -> str:
    """The carry-forward reason for an engine-created row that came back DONE in the run's `resumed_from` lineage, else "".

    A completed engine row is never an unfinished row a later stage must be ordered to re-run; an
    unreadable record, a non-DONE head or a row the engine did not create leaves it unreasoned."""
    if not _engine_row_created(raw, rid):
        return ""
    done_run = _lineage_done_run(root, record, snap, rid)
    return f"engine-created row completed (DONE) in run {done_run}; carried forward" if done_run else ""


def _done_unlanded_reason(
    root: Path, record: Path, snap: Optional[resume_snapshot.Snapshot], raw: Mapping, rid: str
) -> str:
    """The carry-forward reason for a plan row that returned DONE in the run's `resumed_from` lineage while its declared writes still carry uncommitted changes, else "".

    Both facts are required: a row with no DONE return, no declared writes, clean writes (delta landed
    or gone) or an unreadable tree stays unreasoned and the drop guard refuses it."""
    declared = raw.get("writes")
    writes = [w for w in declared if isinstance(w, str) and w.strip()] if isinstance(declared, (list, tuple)) else []
    if not writes:
        return ""
    done_run = _lineage_done_run(root, record, snap, rid)
    if not done_run:
        return ""
    from coordinator_core.git.run import run_git

    res = run_git(["status", "--porcelain", "--", *writes], cwd=str(root))
    if res.returncode != 0 or not res.stdout.strip():
        return ""
    dirty = sorted({line[3:].strip() for line in res.stdout.splitlines() if len(line) > 3})
    return (
        f"returned DONE in run {done_run}; delta still uncommitted in {', '.join(dirty)}; "
        "carried forward for landing, not re-run"
    )


def _done_reply_reason(
    root: Path, record: Path, snap: Optional[resume_snapshot.Snapshot], run_id: str, rid: str
) -> str:
    """The carry-forward reason for a row whose persisted return heads DONE in this run or its `resumed_from` lineage, whatever the state of its writes, else "".

    A DONE reply is finished work: the row is not an unfinished row a later stage must be ordered to
    re-run. A row with no DONE reply, or an unreadable record, stays unreasoned and the drop guard refuses it."""
    done_run = ""
    if run_id and safe_id(run_id):
        try:
            text = (row_returns.read(record_dir(root, run_id)).get(rid) or {}).get("text") or ""
        except (ValueError, OSError):
            text = ""
        head = row_returns._STATUS_RE.search(text)
        if head is not None and head.group(1).upper() == "DONE":
            done_run = run_id
    done_run = done_run or _lineage_done_run(root, record, snap, rid)
    return f"returned DONE in run {done_run}; finished, carried forward, not re-run" if done_run else ""


def _lineage_done_run(root: Path, record: Path, snap: Optional[resume_snapshot.Snapshot], rid: str) -> str:
    """The first run in the `resumed_from` lineage whose persisted return for `rid` heads DONE, else "" (also on any unreadable record)."""
    cur = _refire_prior(record, snap)
    seen: set = set()
    for _ in range(_ENGINE_ROW_LINEAGE_HOPS):
        if not cur or cur in seen or not safe_id(cur):
            break
        seen.add(cur)
        try:
            text = (row_returns.read(record_dir(root, cur)).get(rid) or {}).get("text") or ""
            head = row_returns._STATUS_RE.search(text)
            if head is not None and head.group(1).upper() == "DONE":
                return cur
            prev = (requirements_ledger.read_run(record_dir(root, cur)) or {}).get(requirements_ledger.RESUMED_FROM_FIELD)
        except (ValueError, OSError, requirements_ledger.LedgerRefused):
            return ""
        cur = prev if isinstance(prev, str) else ""
    return ""


_NODEID_RE = re.compile(r"[\w./\\-]+\.py::[\w.:]+(?:\[[^\]\s]*\])?")


def _ruled_pre_existing_reason(
    root: Path, record: Path, snap: Optional[resume_snapshot.Snapshot], run_id: str, rid: str
) -> str:
    """The reason for a row whose halted run's PARTIAL return names failing pytest nodeids that the EM
    ruled all pre_existing, else "". Fails closed: no halted run, no PARTIAL head, no nodeid, any
    unruled nodeid or an unsafe run key leaves the row unreasoned."""
    from coordinator_core.ops.pre_existing_ruling import ruled_pre_existing

    prior = _refire_prior(record, snap)
    if not prior or not run_id:
        return ""
    try:
        text = (row_returns.read(record_dir(root, prior)).get(rid) or {}).get("text") or ""
        head = row_returns._STATUS_RE.search(text)
        if head is None or head.group(1).upper() != "PARTIAL":
            return ""
        failing = list(dict.fromkeys(m.rstrip(".:") for m in _NODEID_RE.findall(text)))
        if not failing:
            return ""
        ruled = ruled_pre_existing(root, run_id, failing)
    except (ValueError, OSError, requirements_ledger.LedgerRefused):
        return ""
    if any(n not in ruled for n in failing):
        return ""
    first = failing[0]
    return f"PARTIAL; only red is ruled pre_existing: {first}: {ruled[first]}"


def _run_started_at(root: Path, run_id: str) -> float:
    """Earliest mtime among the run record's files, 0.0 when the record is absent."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        return min((p.stat().st_mtime for p in record_dir(root, run_id).iterdir() if p.is_file()), default=0.0)
    except (OSError, ValueError):
        return 0.0


def _premise_report_in_prior_leg(root: Path, plan_posix: str, pred: str, run_started: float) -> str:
    """The repo-relative DONE report of premise row `pred` written since this run's record began, else
    ``""``. A writes-nothing premise lands no commit and stays `open`, so the report is the only proof it
    ran. A refire sets the report aside as `<id>.prior.md`, so both spellings count. Two bounded file
    reads, no git spawn."""
    live = _dispatch_report_path(plan_posix, pred)
    for rel in (live, live[: -len(".md")] + ".prior.md"):
        try:
            path = root / rel
            if path.stat().st_mtime < run_started:
                continue
            text = path.read_text(encoding="utf-8")
        except (OSError, ValueError):
            continue
        if _DELIVERED_REPORT_RE.search(text) and not _UNDELIVERED_REPORT_RE.search(text):
            return rel
    return ""


def _settle_ran_premises(
    rows: list, raw_by_id: Mapping[str, Mapping], root: Path, plan_posix: str, run_id: str
) -> tuple[list, dict[str, str]]:
    """`(rows, {premise id: report})` for a refire: a writes-nothing premise row that already finished in
    a prior leg is dropped from `rows` (it stays `open` forever, so keeping it re-runs it every leg and
    holds its dependents behind it) and every epistemic-premise edge onto it is stripped."""
    ran: dict[str, str] = {}
    started: Optional[float] = None
    ids = {r.id for r in rows}
    for row in rows:
        for edge in row.depends_on:
            pred = edge.get("chunk") if isinstance(edge, Mapping) else None
            if (
                not isinstance(edge, Mapping)
                or edge.get("gate_kind") != EPISTEMIC_PREMISE
                or pred in ran
                or pred not in ids
                or raw_by_id.get(pred, {}).get("writes") != []
            ):
                continue
            started = _run_started_at(root, run_id) if started is None else started
            report = _premise_report_in_prior_leg(root, plan_posix, str(pred), started)
            if report:
                ran[str(pred)] = report
    if not ran:
        return rows, ran

    def _strip(row):
        edges = [
            e for e in row.depends_on
            if not (isinstance(e, Mapping) and e.get("gate_kind") == EPISTEMIC_PREMISE and e.get("chunk") in ran)
        ]
        return row._replace(depends_on=edges) if len(edges) != len(row.depends_on) else row

    return [_strip(r) for r in rows if r.id not in ran], ran


def _held_behind_reason(
    raw: Mapping,
    raw_by_id: Mapping[str, Mapping],
    resume_snap: Optional[resume_snapshot.Snapshot],
) -> str:
    """`held behind <id> (<gate_kind>)` when the row carries a runtime-order edge onto a predecessor
    that is itself unfinished (dispatchable and not landed per the snapshot), else ``""``."""
    held: list[str] = []
    for edge in raw.get("depends_on") or ():
        if not isinstance(edge, Mapping) or edge.get("gate_kind") not in _RUNTIME_ORDER_GATE_KINDS:
            continue
        pred = str(edge.get("chunk"))
        pred_raw = raw_by_id.get(pred)
        if pred_raw is None or (resume_snap is not None and pred in resume_snap.not_to_run):
            continue
        if (with_canonical_disposition(pred_raw) or {}).get("disposition") in NON_DISPATCHABLE_DISPOSITIONS:
            continue
        held.append(f"{pred} ({edge.get('gate_kind')})")
    return "held behind " + ", ".join(held) if held else ""


def _record_staging_drops(record: Path, run_id: str, dropped: Sequence[Mapping[str, str]]) -> None:
    """One `staging_drop` notes line per dropped row, skipping a (row, reason, run) already held."""
    if not dropped:
        return
    from datetime import datetime, timezone

    from coordinator_core.atomic_append import append_line
    from coordinator_core.session.declared_writes import declare_write

    notes = record / NOTES_FILE
    notes.parent.mkdir(parents=True, exist_ok=True)
    held = {(e["id"], e["reason"], e["run"]) for e in run_notes.drop_entries(notes)}
    at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    wrote = False
    for d in dropped:
        if (d["id"], d["reason"][: run_notes.REASON_CAP], run_id) in held:
            continue
        append_line(notes, run_notes.drop_line(d["id"], d["reason"], at, run_id))
        wrote = True
    if wrote:
        declare_write(notes)


def _adopts_stranded(raw: Optional[Mapping]) -> bool:
    """True exactly when the plan-task is em-inferred and its rationale names the token `stranded`."""
    auth = (raw or {}).get("authorization")
    if not isinstance(auth, Mapping) or auth.get("source") != "em-inferred":
        return False
    return re.search(r"\bstranded\b", str(auth.get("rationale") or "")) is not None


def derive_held_ids(
    raw_by_id: Mapping[str, Mapping],
    recorded: Optional[Mapping],
    staged_ids: Sequence[str],
    landed_ids: Sequence[str] = (),
) -> tuple[str, ...]:
    """Plan chunks a ledger resume holds unrun, in spine order.

    A `recorded` manifest that carries `held_ids` keeps them. One recorded before the key existed
    yields the executor-run (non-`verification`) spine rows it neither staged, owed, gated nor
    slot-withheld, that this stage does not stage and that `landed_ids` does not name. No recorded
    manifest yields ``()``: nothing says what the run ran.

    Trap: `held_ids` is serialised only when non-empty, so a manifest written by an earlier ledger
    resume that held nothing reads as pre-change; `landed_ids` (the gate's resume snapshot) is what
    keeps the rows that run landed from being re-derived as held.
    """
    if not isinstance(recorded, Mapping):
        return ()
    if "held_ids" in recorded:
        return tuple(str(i) for i in recorded.get("held_ids") or ())
    seen = {str(i) for i in (*staged_ids, *landed_ids)}
    for key in ("rows", "owed", "gated", "slot_withheld", "engine_rows"):
        seen.update(str(r.get("id")) for r in recorded.get(key) or () if isinstance(r, Mapping))
    return tuple(
        rid
        for rid, raw in raw_by_id.items()
        if rid not in seen
        and raw.get("disposition", "open") in _MINTED_DISPOSITIONS
        and raw.get("change_kind") != "verification"
    )


def without_held_rows(
    rulable: Sequence[str], held_ids: Sequence[str], raw_by_id: Mapping[str, Mapping]
) -> tuple[str, ...]:
    """`rulable` less the register rows a held chunk serves: they have unrun work, so the ledger
    loop recovers them rather than yielding to an EM ruling."""
    served = {
        str(r) for cid in held_ids for r in (raw_by_id.get(cid) or {}).get("register_rows") or ()
    }
    return tuple(r for r in rulable if r not in served)


def _recorded_manifest(record: Path) -> Optional[dict]:
    """The run's previously staged `manifest.json`, or None when absent or unreadable."""
    try:
        data = json.loads((record / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _recorded_misses_resume_rows(record: Path, only_rows) -> bool:
    """True when a resume names a row the recorded manifest neither stages nor owes, so an
    `already_staged` reply would leave it without an executor; the caller restages instead.
    A gated manifest withholds the resume rows wholesale and never restages."""
    if not only_rows:
        return False
    manifest = _recorded_manifest(record)
    if manifest is None or manifest.get("gated"):
        return False
    covered = {str(r.get("id")) for key in ("rows", "owed") for r in manifest.get(key) or () if isinstance(r, Mapping)}
    return any(str(i) not in covered for i in only_rows)


def _baselined_write_paths(root: Path, rows: Sequence[ManifestRow]) -> list[str]:
    """Every non-adopting row's declared file write (directories and globs are skipped), deduped in
    declared order: the path set `_stage_write_baseline` answers for and the preimage freeze covers."""
    return _file_writes(root, [r for r in rows if not r.adopts_stranded])


def _file_writes(root: Path, rows: Sequence[ManifestRow]) -> list[str]:
    """Every declared file write of `rows` (directories and globs are skipped), deduped in declared order."""
    paths: list[str] = []
    root_s = str(root)
    for r in rows:
        for w in _declared_writes(r):
            if any(ch in w for ch in "*?[") or w.endswith("/") or os.path.isdir(os.path.join(root_s, w)):
                continue
            paths.append(w)
    return _dedupe_preserve_order(paths)


def _freeze_write_preimages(
    root: Path, sizing_rel: Optional[str], record: Optional[Path], paths: Sequence[str], notes: Optional[list] = None
) -> dict[str, Optional[str]]:
    """The declared file-write paths' pre-mutation view (`write_baseline.stage_preimages`), frozen
    before the stage's first colliding mutation of them: a stage-owned creation after the freeze
    reads as absent (explicit null) in the baseline, never as its created bytes. Empty on no paths."""
    file_paths = [
        w for w in paths
        if isinstance(w, str) and w and not any(ch in w for ch in "*?[") and not w.endswith("/")
        and not os.path.isdir(os.path.join(str(root), w))
    ]
    if not file_paths:
        return {}
    return _write_baseline.stage_preimages(
        root, _dedupe_preserve_order(file_paths), sizing_rel, record.name if record is not None else "", notes
    )


def _stage_write_baseline(
    root: Path, rows: Sequence[ManifestRow], record: Optional[Path] = None, sizing_rel: Optional[str] = None,
    preimages: Optional[Mapping[str, Optional[str]]] = None, notes: Optional[list] = None,
) -> dict:
    """Fingerprint every non-adopting row's declared file write (absent -> None); directories and globs are skipped.
    Spawn-free; runs at stage, before any executor.

    Trap: a takeover (`takeover.jsonl`, no halted base) keeps the recorded baseline for every path it
    covers, since the dead session's edits already sit in the live tree.
    Trap: a refire (`record` holds a `halted.json` carrying `run_base_sha`) keeps the baseline the
    halted run's own stage recorded for every path it covers, since the live tree already holds that
    fire's output. A refire never reads the live tree: a path the prior manifest never baselined (or
    a manifest that is absent, unreadable or lacks `write_baseline`) takes its blob at the run base,
    an in-process object read (one `git cat-file --batch --filters` only for conversions it cannot
    reproduce); a failed lookup raises `RefireBaselineError`.
    Trap: `preimages` (frozen at stage entry, before the stage's first colliding mutation of a
    declared path) supply the pre-mutation view for every fresh path they cover: a path the stage
    itself created after the freeze carries an explicit null, so a worker's identical rewrite of it
    cannot read unchanged-since-stage. Prior-manifest and run-base precedence govern refire and
    takeover paths first; a preimage never overrides either."""
    from coordinator_core.ops.dispatch_emit import resume_gate

    prior: Mapping = {}
    source = _baseline_source(root, record)
    base = halted_run_base(source) if source is not None else None
    if base:
        recorded = (_recorded_manifest(source) or {}).get("write_baseline")
        if isinstance(recorded, Mapping):
            prior = recorded
    elif record is not None and resume_gate.takeover_recorded(record):
        recorded = (_recorded_manifest(record) or {}).get("write_baseline")
        if isinstance(recorded, Mapping):
            prior = recorded
    wanted = _baselined_write_paths(root, rows)
    frozen = preimages if isinstance(preimages, Mapping) else {}
    missing = [p for p in wanted if p not in prior]
    if base:
        fresh = _run_base_blobs(root, base, missing)
    else:
        fresh = {p: frozen[p] for p in missing if p in frozen}
        rest = [p for p in missing if p not in fresh]
        if rest:
            fresh.update(_write_baseline.exclude_halted_withheld(
                root, _write_baseline.capture(root, rest), sizing_rel, record.name if record is not None else "", notes
            ))
    return {p: prior[p] if p in prior else fresh[p] for p in wanted if p in prior or p in fresh}


def _baseline_inherit_source(root: Path, record: Optional[Path]) -> Optional[Path]:
    """The record a refire or takeover inherits its recorded marker from (None: a first stage)."""
    from coordinator_core.ops.dispatch_emit import resume_gate

    source = _baseline_source(root, record)
    inherit_from = source if source is not None and halted_run_base(source) else None
    if inherit_from is None and record is not None and resume_gate.takeover_recorded(record):
        inherit_from = record
    return inherit_from


def _stage_inherits_baseline(root: Path, record: Optional[Path]) -> bool:
    """True when this stage keeps a refire's or takeover's recorded baseline answer."""
    return _baseline_inherit_source(root, record) is not None


def _stage_foreign_at_baseline(root: Path, record: Optional[Path], write_baseline: Mapping) -> dict:
    """The dirty-at-baseline marker (`write_baseline.foreign_at_baseline`) for this stage. A first stage
    derives it from the baseline it just captured; a refire (`_baseline_source` finds the chain's first
    halted record) inherits the first stage's marker. Either marker then drops every path the run's own
    chain wrote (`write_baseline.without_carried`), so one run's own earlier dirt is never re-labelled
    foreign, including when no predecessor holds a halted base; a peer's dirt the chain never wrote stays
    foreign."""
    inherit_from = _baseline_inherit_source(root, record)
    if inherit_from is not None:
        inherited = (_recorded_manifest(inherit_from) or {}).get("foreign_at_baseline")
        if isinstance(inherited, Mapping):
            marker = {p: s for p, s in inherited.items() if p in write_baseline and isinstance(s, str)}
        else:
            marker = {}
    else:
        marker = _write_baseline.foreign_at_baseline(root, write_baseline)
    if record is None:
        return marker
    return _write_baseline.without_carried(root, record, marker) or {}


def _baseline_source(root: Path, record: Optional[Path]) -> Optional[Path]:
    """The record whose baseline a refire inherits: `record` itself when it holds a halted base, else
    the OLDEST `resumed_from` predecessor holding one (None: no refire).

    Trap: the oldest wins, never the nearest. An intermediate pass baselined against the tree the
    first pass already edited, so only the first pass's baseline still sees that edit as written work.
    The walk is cycle-safe, capped at `CARRIED_HOP_CAP` hops, and ends quietly on a bad link."""
    if record is None:
        return None
    if halted_run_base(record):
        return record
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    found: Optional[Path] = None
    visited = {record.name}
    cur = record
    for _ in range(rl.CARRIED_HOP_CAP):
        prev = (rl.read_run(cur) or {}).get(rl.RESUMED_FROM_FIELD)
        if not (isinstance(prev, str) and prev not in visited):
            break
        try:
            cur = record_dir(root, prev)
        except ValueError:
            break
        visited.add(prev)
        if halted_run_base(cur):
            found = cur
    return found


class RefireBaselineError(AskStageError):
    """A refire's write baseline could not be read at the halted run's `run_base_sha`."""


class RefireBaselineInfraError(AskStageError):
    """`git cat-file` timed out or could not launch twice: an infra failure, not a verdict on the base."""


def _run_base_blobs(root: Path, base: str, paths: Sequence[str]) -> dict[str, Optional[str]]:
    """`blob_sha` of each path's content at commit `base` after checkout conversion (None: absent there).

    Trap: the domain is `kept_work.fingerprint` (raw working-tree bytes), so the base content is the
    checkout-converted blob; a committed blob sha would never equal an unchanged file under an eol rule.
    Zero spawns on the common path (an in-process object read). A path whose checkout conversion
    cannot be reproduced in process (`filter=`, `text=auto`, a config-set eol, `core.autocrlf` truthy at
    any config level, an included or env-injected config, native CRLF) takes one
    `git cat-file --batch --filters` for all such paths together, retried once when that
    spawn times out or cannot launch, and succeeds."""
    if not paths:
        return {}
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.git.git_state import read_commit, read_tree_spine
    from coordinator_core.ops.dispatch_emit.kept_work import blob_sha

    fail = f"refire write_baseline: cannot read paths at run_base_sha {base}"
    if any(ch.isspace() for p in paths for ch in p):
        raise RefireBaselineError(f"{fail} (a whitespace path cannot be named to cat-file --batch)")
    commit = read_commit(root, base)
    if commit is None:
        raise RefireBaselineError(f"{fail} (not a readable commit)")
    spine = read_tree_spine(root, list(paths), root_tree_sha=commit.tree)
    if spine is None:
        raise RefireBaselineError(f"{fail} (unreadable tree)")
    common = resolve_git_common_dir(root)
    config_forces_git = _config_forces_git(root)
    out: dict[str, Optional[str]] = {}
    needs_git: list[str] = []
    for p in paths:
        entry = spine.get(p.rpartition("/")[0], {}).get(p.rpartition("/")[2])
        if entry is None or entry[0] in (0o40000, 0o160000):
            out[p] = None
            continue
        obj = read_object(common, entry[1])
        if obj is None or obj[0] != "blob":
            raise RefireBaselineError(f"{fail} (blob {entry[1]} of {p} unreadable)")
        data = obj[1]
        if entry[0] != 0o120000:
            converted = None if config_forces_git else _checkout_convert(root, p, data)
            if converted is None:
                needs_git.append(p)
                continue
            data = converted
        out[p] = blob_sha(data)
    if needs_git:
        out.update(_git_filtered_blobs(root, base, needs_git, fail))
    return {p: out[p] for p in paths}


def _git_filtered_blobs(root: Path, base: str, paths: Sequence[str], fail: str) -> dict[str, Optional[str]]:
    """`blob_sha` of each path at `base` as git's checkout converts it: one `git cat-file --batch --filters`, retried once on a launch or timeout failure."""
    import uuid

    from coordinator_core.git.run import run_git
    from coordinator_core.ops.dispatch_emit.kept_work import blob_sha

    # Git's `--filters` header reports the unconverted size, so entries are split on a sentinel
    # object (answered `<sentinel> missing`), never on the header size.
    tok = uuid.uuid4().hex
    lines = [base, f"{tok}0"]
    for i, p in enumerate(paths, 1):
        lines += [f"{base}:{p} {p}", f"{tok}{i}"]
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    for attempt in (1, 2):
        res = run_git(["cat-file", "--batch", "--filters"], cwd=str(root), input=payload)
        launch_failed = getattr(res, "timed_out", False) or res.returncode in (-1, 127)
        if not launch_failed:
            break
        if attempt == 2:
            cause = "timed out" if getattr(res, "timed_out", False) or res.returncode == -1 else "could not be launched"
            raise RefireBaselineInfraError(
                f"refire write_baseline: git cat-file {cause} twice at run_base_sha {base} "
                f"(rc={res.returncode}); infra failure, the base is not known to be unreadable"
            )
    data = res.stdout_bytes
    segments: list[bytes] = []
    pos = 0
    for i in range(len(paths) + 1):
        end = data.find(f"{tok}{i} missing\n".encode(), pos)
        if res.returncode != 0 or end < 0:
            raise RefireBaselineError(f"{fail} (git cat-file rc={res.returncode})")
        segments.append(data[pos:end])
        pos = end + len(f"{tok}{i} missing\n")
    out: dict[str, Optional[str]] = {}
    common = _write_baseline.common_dir_for(root)
    for i, seg in enumerate(segments):
        head, _, body = seg.partition(b"\n")
        parts = head.split(b" ")
        if i == 0:
            if len(parts) != 3 or parts[1] != b"commit":
                raise RefireBaselineError(f"{fail} (not a commit)")
            continue
        if len(parts) == 3 and parts[1] == b"blob":
            blob = body[:-1]
            out[paths[i - 1]] = blob_sha(blob)
            _write_baseline.persist_raw(common, blob)
        else:
            out[paths[i - 1]] = None
    return out


_CONFIG_CONVERSION_KEY = re.compile(r"^\s*(?:autocrlf\s*(?:=\s*(?P<crlf>[^\s#;]*))?|eol\s*=|attributesfile\s*=|\[\s*include)", re.I | re.M)
_CONFIG_ENV_KEYS = ("GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS")


def _config_forces_git(root: Path) -> bool:
    """True when any config level git reads could change checkout conversion, or cannot be read here.

    Over-triggering only costs the one spawn; under-triggering would baseline the wrong content.
    Levels: system (`GIT_CONFIG_NOSYSTEM`/`GIT_CONFIG_SYSTEM`), global (`GIT_CONFIG_GLOBAL`, else
    XDG then `~/.gitconfig`), repo, and `config.worktree`; env-injected config and any `[include`
    section force it."""
    import os

    from coordinator_core.git.content_hash import _read_text_scoped, _system_gitconfig_paths
    from coordinator_core.git.git_dir import resolve_git_common_dir, resolve_git_dir

    env = os.environ
    if any(env.get(k) for k in _CONFIG_ENV_KEYS):
        return True
    if env.get("GIT_CONFIG_NOSYSTEM"):
        files: list[Path] = []
    elif env.get("GIT_CONFIG_SYSTEM"):
        files = [Path(env["GIT_CONFIG_SYSTEM"])]
    else:
        files = list(_system_gitconfig_paths())
    if "GIT_CONFIG_GLOBAL" in env:
        if env["GIT_CONFIG_GLOBAL"]:
            files.append(Path(env["GIT_CONFIG_GLOBAL"]))
    else:
        try:
            home = Path.home()
        except (RuntimeError, KeyError):
            return True
        xdg = env.get("XDG_CONFIG_HOME")
        files.append((Path(xdg) if xdg else home / ".config") / "git" / "config")
        files.append(home / ".gitconfig")
    files += [resolve_git_common_dir(root) / "config", resolve_git_dir(root) / "config.worktree"]
    for cfg in files:
        for m in _CONFIG_CONVERSION_KEY.finditer(_read_text_scoped(cfg) or ""):
            if (m.group("crlf") or "true").lower() not in ("false", "input"):
                return True
    return False


def _checkout_convert(root: Path, rel: str, data: bytes) -> Optional[bytes]:
    """`data` as git's checkout would write `rel`: LF->CRLF under an explicit `eol=crlf`, verbatim when
    nothing converts, None when the conversion is not reproduced in process (the caller takes git)."""
    from coordinator_core.git.checkin_attrs import BINARY, TEXT, UNSET, checkin_disposition
    from coordinator_core.git.content_hash import _attributes_pattern_matches, _clean_filter_may_apply, _read_text_scoped
    from coordinator_core.git.git_dir import resolve_git_dir

    if _clean_filter_may_apply(root, rel):
        return None
    disposition = checkin_disposition(root, rel)
    if disposition == BINARY:
        return data
    if disposition not in (TEXT, UNSET):
        return None
    eol: Optional[str] = None
    parts = rel.split("/")
    # Later wins: shallow to deep `.gitattributes`, then `info/attributes`, which git ranks highest.
    candidates = [
        (root.joinpath(*parts[:depth]) / ".gitattributes", "/".join(parts[depth:])) for depth in range(len(parts))
    ]
    candidates.append((resolve_git_dir(root) / "info" / "attributes", rel))
    for attrs, sub in candidates:
        text = _read_text_scoped(attrs)
        for line in (text or "").splitlines():
            toks = line.split("#", 1)[0].split()
            if len(toks) > 1 and _attributes_pattern_matches(toks[0], sub):
                for tok in toks[1:]:
                    if tok == "text=auto" or tok.startswith("working-tree-encoding="):
                        return None
                    if tok.startswith("eol="):
                        eol = tok[4:]
    if disposition == UNSET:
        return data
    if eol is None:
        import os

        return None if os.linesep == "\r\n" else data
    if eol == "lf":
        return data
    if eol == "crlf":
        return re.sub(rb"(?<!\r)\n", b"\r\n", data)
    return None


def manifest_payload(
    root: Path, manifest: StageManifest, run_id: Optional[str] = None,
    write_entry_baseline: Optional[Mapping[str, Optional[str]]] = None,
) -> dict:
    """`manifest.to_json()` plus `head_sha`: the execute-start HEAD (stage commits nothing), None when unresolvable.

    Adds `outside_credited` (`[{id, sha}]`) when a dropped row was credited as landed outside the executor,
    so the stage reply names each credited row and sha beside the one notes line.
    Adds `write_entry_baseline` (`{declared write path: kept_work.fingerprint at work entry}`, taken
    after every stage-owned write) when given and non-empty: the manifest's `write_baseline` is the
    pre-stage view (a stage-created path holds null there), this map the state work actually starts
    from, so a stage-owned creation alone cannot read as worker delivery by differing from the
    pre-stage blob."""
    payload = {**manifest.to_json(), "head_sha": read_head_sha(root)}
    if write_entry_baseline:
        payload["write_entry_baseline"] = dict(write_entry_baseline)
    if run_id:
        from coordinator_core.ops.dispatch_emit import ask_fanout_contract

        overrun = requirements_ledger.ask_load_overrun(root, run_id)
        if overrun:
            payload["ask_load_overrun"] = overrun
            logging.getLogger(__name__).warning("%s: %s", run_id, overrun)
        pinned = ask_fanout_contract.pinned_run_base(root, run_id, payload)
        if pinned and pinned != payload["head_sha"]:
            payload["run_base_sha"] = pinned
    credited = [
        {"id": d["id"], "sha": m.group(1)}
        for d in manifest.dropped_rows
        if (m := _OUTSIDE_CREDIT_RE.match(str(d.get("reason") or "")))
    ]
    if credited:
        payload["outside_credited"] = credited
    return payload


def _consume_park_marker(root: Path, run_id: str) -> Optional[dict]:
    """The `stop_after_source` dict (`{run_id, from, inherited}`) when the run, or an ancestor in its lineage,
    holds a `stop_after == "plan"` marker the run has not yet parked on; None otherwise. The run's own marker is unlinked only
    once `halted.json` records the park, so a parked reply lost in relay parks again rather than staging
    past the revise. An ancestor's marker is never unlinked here: a successor with no park recorded
    parks, and one whose `halted.json` records the park has discharged it. A marker written after its
    pass staged (`stop_after_plan_live`) is stale and never counts. An absent, unreadable or
    malformed marker and a lineage without one is None. An ancestor reached through a resume edge that
    already recorded its park is discharged (`stop_after_source`), so a refire never re-parks on it."""
    try:
        dir_ = record_dir(root, run_id)
    except ValueError:
        return None
    marker = dir_ / STOP_AFTER_FILE
    source = stop_after_source(root, run_id)
    if source is None:
        return None
    halted = halted_run._read(dir_)  # bounded: a stalled read raises IoIndeterminate to `_handler`
    if not (isinstance(halted, dict) and park_discharged(halted)):
        return source
    if stop_after_plan_live(dir_):
        try:
            marker.unlink()
        except OSError:
            pass
    return None


PLAN_EXECUTING_STAMP_KEY = "plan_executing_stamp"


def stamp_plan_executing(root: Path, plan_rel: str) -> dict:
    """Advance the plan a warp run just staged from draft/reviewed/approved to `executing`; never raises.

    Replies `{plan, outcome}`: `stamped` (flipped in process; the run's next checkpoint or terminal commit
    carries it, so the stage leg spawns no git and makes no commit), `unchanged` (a minted spine, an unreadable plan, or any other status: left byte-identical) or
    `refused` (+ `error`; the staging stands). A CRLF plan keeps CRLF.

    Lives on the stage leg because staging is the one point every warp run passes, including a run that
    halts before close; `roadmap.plan_gate` counts `executing` as plan-approved. Called by
    `dispatch.ask_stage` and by `dispatch.ask_gate`'s resume legs, never inside `stage()`: its refusals
    raise and a stamp failure must not turn a staged manifest into one. No process spawn.
    """
    out = {"plan": plan_rel, "outcome": "unchanged"}
    if plan_rel.endswith(SPINE_SUFFIX):
        return out
    try:
        from coordinator_core.ops.dispatch_emit.plan_row_coding import advance_to_executing
        from coordinator_core.locked_write import MutateAbort, locked_rmw
        from coordinator_core.ops.plan_status_transition import _FLIPPABLE_STATUSES_ORDER

        plan = contained_path(root / plan_rel, [root])
        if plan is None or not plan.is_file():
            return out
        raw = plan.read_bytes()
        crlf = b"\r\n" in raw
        pre = _FLIPPABLE_STATUSES_ORDER[: _FLIPPABLE_STATUSES_ORDER.index("executing")]
        split = split_frontmatter(raw.decode("utf-8"))
        if split is None or read_fm_field_unquoted(split.fm_text, "status") not in pre:
            return out
        def flip(old: str) -> str:
            text = old.replace("\r\n", "\n")
            new = advance_to_executing(text)
            if new is text:
                raise MutateAbort("status moved before the stamp")
            return new.replace("\n", "\r\n") if crlf else new

        try:
            locked_rmw(plan, flip, repo_root=root)
        except MutateAbort:
            return out
        out["outcome"] = "stamped"
    except Exception as exc:  # noqa: BLE001 -- a stamp failure never halts a staged run
        out["outcome"] = "refused"
        out["error"] = f"{type(exc).__name__}: {exc}"
    return out


@dataclass(frozen=True)
class _PlanParse:
    """One parse of a plan: its text, raw rows by id, provisioned sibling roots, spine rows and exclusions."""

    plan_text: str
    raw_by_id: Mapping[str, dict]
    sibling_roots: Mapping[str, Path]
    rows: tuple
    exclusions: tuple


#: Commits the refire's first-parent checkpoint walk inspects before giving up.
_CHECKPOINT_WALK_CAP = 500


def _checkpoint_landed_chunks(root: Path, plan_path: Path, plan_text: str, raw_by_id: Mapping[str, Mapping]) -> dict:
    """`{(plan rel, row id): checkpoint sha}` for the open rows a same-plan checkpoint in HEAD's
    first-parent history already landed (in-process walk, no spawn); `{}` when none or HEAD is unborn.
    Trap: `Checkpoint-Not-Landed` checkpoints count here (`honour_open_runs=False`): a refire is
    run-internal and the halted run's own wave commits are done."""
    open_ids = frozenset(
        i for i, raw in raw_by_id.items() if raw.get("disposition") in (None, "open")
    )
    if not open_ids:
        return {}
    from coordinator_core.git.git_state import head_sha
    from coordinator_core.ops.dispatch_emit.checkpoint_stamp import checkpoint_rows_landed, plan_created_floor

    head = head_sha(root)
    if not head:
        return {}
    plan_rel = _rel(root, plan_path)
    walk = checkpoint_rows_landed(
        root, plan_rel, head, open_ids, floor_epoch=plan_created_floor(plan_text), cap=_CHECKPOINT_WALK_CAP,
    )
    return {(plan_rel, rid): sha for sha, ids in walk.landed.items() for rid in ids}


def _parse_plan(
    root: Path, plan_path: Path, plan_text: str, *, restore_run: str | None = None, resume: bool = False,
) -> _PlanParse:
    """Parse `plan_text` once; `InvalidChangeKindError` from the spine read propagates. With `resume`
    (a refire or resume stage) an open row a same-plan checkpoint landed is excluded as `checkpoint-landed`,
    never staged again."""
    raw_by_id = {
        raw["id"]: raw
        for raw in load_rows(plan_text).rows
        if isinstance(raw, dict) and isinstance(raw.get("id"), str)
    }
    from coordinator_core.ops.dispatch_emit.ask_stage_plan import zero_path_selected_test_refusal

    if (zero_path_refusal := zero_path_selected_test_refusal(raw_by_id)):
        raise AskStageError(zero_path_refusal)
    sibling_roots = provisioned_sibling_roots(raw_by_id.values(), root)
    exclusions: list = []
    from coordinator_core.ops.dispatch_emit.sizing_fire import evicted_coded_rows

    rows = read_spine(
        plan_path,
        exclusions=exclusions,
        keep_coded=evicted_coded_rows(root, tuple(raw_by_id.values()), restore_run),
        landed_plan_chunks=_checkpoint_landed_chunks(root, plan_path, plan_text, raw_by_id) if resume else None,
        cleared_gate_owners=own_gate_owners(raw_by_id.values(), root) | frozenset(sibling_roots),
        plan_text=plan_text,
    )
    return _PlanParse(plan_text, raw_by_id, sibling_roots, tuple(rows), tuple(exclusions))


def _escaping_write_refusal(
    root: Path, plan_rel: Optional[str], only_rows, *, parse_out: Optional[list] = None
) -> Optional[str]:
    """The `CrossRepoWriteError` text for a full-plan stage whose rows write outside every checkout, else None.
    Runs before the record dir exists, so a hard refusal leaves nothing on disk; `stage()` re-checks
    approval and grants. Any other failure is left for `stage()` to report. A successful parse is
    appended to `parse_out` for the caller to hand to `stage()`."""
    if not plan_rel or only_rows is not None:
        return None
    try:
        plan_path = contained_path(root / plan_rel, [root])
        if plan_path is None or not plan_path.is_file():
            return None
        parse = _parse_plan(root, plan_path, plan_path.read_text(encoding="utf-8"))
        if parse_out is not None:
            parse_out.append(parse)
        check_cross_repo_writes(parse.rows, root, approved=True)
    except CrossRepoWriteError as exc:
        return str(exc)
    except Exception:
        return None
    return None


def _slot_granted_ids(run_id: str, session_id: Optional[str], raw_by_id: Mapping[str, Mapping]) -> frozenset[str]:
    """Ids of the open `needs_slot` rows the run's current slot grant admits; empty when no row needs a slot.
    One `check_slot_grant` read (the grantee's first read writes the START-window receipt, so this stage
    read counts as that first read); each row's declared peak is judged against the record's
    `declared_peak_mb` in memory. An unreadable or non-covering grant admits nothing. Never raises."""
    try:
        rows = slot_withheld_rows(raw_by_id)
        if not rows:
            return frozenset()
        from coordinator_core.group_em import slot_grant
        from coordinator_core.ops.dispatch_emit.live_leg import _declared_peak_mb

        granted, record = slot_grant.check_slot_grant(session_id or "", run_id, peak_mb=None)
        if not granted or not isinstance(record, Mapping):
            return frozenset()
        cap = record.get("declared_peak_mb")
        covers = isinstance(cap, (int, float)) and not isinstance(cap, bool)
        admitted = set()
        for row in rows:
            peak = _declared_peak_mb(raw_by_id[row["id"]])
            if peak is None or (covers and peak <= cap):
                admitted.add(row["id"])
        return frozenset(admitted)
    except Exception:  # noqa: BLE001 -- fail closed: the row stays withheld
        return frozenset()


def _slot_sha(granted: Collection[str]) -> str:
    """sha256 of the sorted granted ids; "" when none is granted (the receipt's no-grant state)."""
    if not granted:
        return ""
    return hashlib.sha256("\n".join(sorted(granted)).encode("utf-8")).hexdigest()


def _slot_order_inputs(
    root: Path, params: Mapping, run_id: str, session_id: Optional[str]
) -> tuple[Optional[frozenset[str]], str, Optional[list[str]]]:
    """`(granted ids, slot_sha, order_entries)` the reuse check and the receipt fingerprint, read before the
    stage. `(None, "", None)` when the plan cannot be read (the stage then computes its own). The grant read is
    skipped when the spine holds no open `needs_slot` row."""
    plan_rel = params.get("plan_path") or None
    sizing_rel = params.get("sizing_path") or None
    if not plan_rel:
        return None, "", None
    try:
        plan_path = contained_path(root / plan_rel, [root])
        if plan_path is None or not plan_path.is_file():
            return None, "", None
        from coordinator_core.ops.dispatch_emit.spine_read import load_rows_memo

        plan_text = plan_path.read_text(encoding="utf-8")
        raw_by_id = {
            raw["id"]: raw
            for raw in (load_rows_memo(plan_text).rows or ())
            if isinstance(raw, dict) and isinstance(raw.get("id"), str)
        }
        run_sizing_rel = sizing_rel or _run_sizing_rel(params.get("commit_sizing_path") or None, plan_text)
    except (OSError, ValueError, TypeError):
        return None, "", None
    granted = _slot_granted_ids(run_id, session_id, raw_by_id)
    order = run_order.read_for_sizing(root, run_id, run_sizing_rel) if run_sizing_rel else []
    return granted, _slot_sha(granted), order


def _spine_sha(root: Path, plan_rel: Optional[str]) -> Optional[str]:
    """sha256 over the plan's parsed task spine (rows, briefs included), or None when there is no readable plan.
    The plan's status stamp is outside the spine, so staging never moves it."""
    if not plan_rel:
        return None
    try:
        plan_path = contained_path(root / plan_rel, [root])
        if plan_path is None or not plan_path.is_file():
            return None
        from coordinator_core.ops.dispatch_emit.spine_read import load_rows_memo

        result = load_rows_memo(plan_path.read_text(encoding="utf-8"))
        raw = json.dumps(list(result.rows or ()), sort_keys=True, default=str)
    except (OSError, ValueError, TypeError):
        return None
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def indeterminate_reply(exc: IoIndeterminate) -> dict:
    """The typed reply for a hot read (`halted.json`, `returns.json`) that stalled past its bound: the
    file's state is unknown, not absent. The run keeps its token and record; nothing is ended."""
    return {
        "indeterminate": True,
        "error": f"io-indeterminate: {exc}",
        "path": exc.path,
        "waited_ms": exc.waited_ms,
        "reconcile": f"Nothing was staged or ended. Re-fire the same dispatch.ask_stage once {exc.path} reads again.",
    }


@register_op("dispatch.ask_stage")
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.ask_stage": params `run_id` (str), exactly one of `plan_path` / `sizing_path`, `writes`.

    Replies `{"manifest_handle": {path, sha256, bytes}}` over the `manifest.json` that `stage()` wrote
    (`StageManifest.to_json()` plus `head_sha`), never the manifest itself; read it with
    `reply_sidecar.read_reply`. A refused request replies `{"error": str}`. A run whose record dir
    carries a `stop_after=plan` marker replies `{"parked": "plan", "plan_path": str|None}` and stages
    nothing, until its `halted.json` records the park; the next call then consumes the marker and stages.
    A required research belt returns `research_belt` with its in-process verdict. Retry a
    `research_leg` verdict with `research_belt_answers=true` once the commissioned answers are written.

    Runs under leg attribution: the process_time row carries `legs` and `handler_thread_ms`.
    """
    token = leg_attribution.begin()
    t0 = time.thread_time()
    try:
        try:
            with halted_run.bounded_marker_reads():
                return _run_ask_stage(params, repo_root)
        except IoIndeterminate as exc:
            return indeterminate_reply(exc)
    finally:
        try:
            fields = {"handler_thread_ms": round((time.thread_time() - t0) * 1000.0, 1)}
            legs = leg_attribution.summary(top=3, floor_ms=50.0)
            if legs:
                fields["legs"] = legs
            op_row_fields.attach(**fields)
        finally:
            leg_attribution.end(token)


def _end_refused_run(root: Path, run_id: str) -> None:
    """A refused stage ends its run: drop the unclaimed token and the live-run-index entry, so the
    refused run holds no path against a later refire. A launcher child's escrowed token is kept for
    its parked script. Never raises: the refusal reply stands."""
    from coordinator_core.ops.dispatch_emit import live_run_index, run_token

    try:
        if run_token.escrowed(root, run_id) is None and not run_token.escrow_unknown(root, run_id):
            run_token.discard(root, run_id)
        live_run_index.remove(root, run_id)
    except Exception:  # noqa: BLE001 -- cleanup must not mask the refusal
        import logging

        logging.getLogger(__name__).warning("ending refused run %s failed", run_id, exc_info=True)


def _record_belt_halt(root: Path, run_id: str, params: dict, reason: str, belt: Optional[dict] = None) -> dict:
    """A belt-refused stage leaves `halted.json` with a refire `next_action`, so refire/resume/abandon have a marker even
    when the script's own halt commit is skipped. A `research_leg` refusal's marker carries `belt_commissions_open`,
    the open ids, and an exit `next_action` naming the commission mark op (`belt_halt_fields`). Returns the
    `belt_halt_fields` it recorded (`{"belt_commissions_open": False}` when none could be derived). Never raises: the refusal reply stands."""
    fields: dict = {"belt_commissions_open": False}
    try:
        from coordinator_core.ops.dispatch_emit import research_leg_answer_route
        from coordinator_core.ops.dispatch_emit.ask_contract import HALT_REFUSAL, refire_next_action_for

        sizing_rel = (
            params.get("sizing_path") or params.get("commit_sizing_path") or _recorded_sizing_rel(root, run_id)
        )
        action = (
            refire_next_action_for(HALT_REFUSAL, run_id=run_id, sizing_rel=sizing_rel, detail=f"stage refused: {reason}")
            if sizing_rel else None
        )
        record = record_dir(root, run_id)
        try:
            prior = halted_run.read_strict(record)
        except ValueError:
            prior = None
        fields = research_leg_answer_route.belt_halt_fields(belt, run_id=run_id, run_dir=record, prior_halt=prior)
        extra = dict(fields)
        action = extra.pop("next_action", None) or action
        halted_run.write_halt_marker(
            record, halted=HALT_REFUSAL, sizing_rel=sizing_rel or None,
            plan_rel=params.get("plan_path") or None, reason=f"stage refused: {reason}", next_action=action,
            extra=extra,
        )
    except Exception:  # noqa: BLE001 -- the refusal reply stands
        logging.getLogger(__name__).warning("recording belt halt for %s failed", run_id, exc_info=True)
    return fields


def _open_belt_rows(belt: dict) -> list:
    """The commission rows a belt reply still holds open: its `commissions`, else its `unanswered` flagged rows."""
    for key in ("commissions", "unanswered"):
        rows = belt.get(key)
        if isinstance(rows, list) and any(isinstance(r, dict) and r.get("id") for r in rows):
            return [r for r in rows if isinstance(r, dict) and r.get("id")]
    return []


def _auto_answer_belt(
    root: Path, run_id: str, params: dict, plan_parse: Optional[_PlanParse], belt: Optional[dict], plan_rel: Optional[str],
) -> Optional[dict]:
    """Answer a `research_leg` belt reply's commissions from the run's corpus-basis, then re-gate once.

    Every mark goes through the commission mark op, so a commission the plan names stays open. All open commissions
    marked: the belt is re-gated with `research_belt_answers=true` and that reply returned (with `auto_answered`).
    Some left open: the original reply narrowed to them. None marked: the reply unchanged. Never raises."""
    if not isinstance(belt, dict) or belt.get("verdict") != "research_leg" or not _open_belt_rows(belt):
        return belt
    try:
        from coordinator_core.ops.dispatch_emit import research_belt_basis_answer

        done = research_belt_basis_answer.auto_answer_from_basis(root, run_id, belt, plan_rel)
        if not done["marked"]:
            return belt
        if done["open"]:
            keep = set(done["open"])
            rows = [r for r in _open_belt_rows(belt) if str(r["id"]) in keep]
            return {**belt, "commissions": rows, "gap_ids": [str(r["id"]) for r in rows], "auto_answered": done["marked"]}
        regated = _pre_stage_research_belt(root, {**params, "research_belt_answers": True}, plan_parse)
        return {**regated, "auto_answered": done["marked"]} if isinstance(regated, dict) else regated
    except Exception:  # noqa: BLE001 -- the refusal of the unanswered belt stands
        logging.getLogger(__name__).warning("auto-answering the belt of %s failed", run_id, exc_info=True)
        return belt


def _belt_refusal(root: Path, run_id: str, params: dict, belt: dict) -> dict:
    """The refusal reply of a non-ok belt: `error`, `research_belt`, and for open commissions the answer route
    (`next_action`), `belt_commissions_open`, `open_commission_ids` and (an unchanged refire) `refire_futile`."""
    from coordinator_core.ops.dispatch_emit import research_leg_answer_route

    reason = belt.get("message") or BELT_COMMISSIONS_OPEN
    fields = _record_belt_halt(root, run_id, params, reason, belt)
    reply: dict = {"error": reason, "research_belt": belt}
    rows = _open_belt_rows(belt) if belt.get("verdict") == "research_leg" else []
    if rows:
        route = research_leg_answer_route.answer_route(
            root, run_id, rows,
            sizing_rel=params.get("sizing_path") or params.get("commit_sizing_path") or None,
            plan_rel=params.get("plan_path") or None,
        )
        reply["error"] = f"{reason}: {route['detail']}"
        reply["next_action"] = route
    reply["belt_commissions_open"] = fields.get("belt_commissions_open") is True
    for key in ("open_commission_ids", "refire_futile"):
        if key in fields:
            reply[key] = fields[key]
    return reply


def _pre_stage_research_belt(
    root: Path, params: dict, plan_parse: Optional[_PlanParse], resolved: Optional[dict] = None,
) -> Optional[dict]:
    from coordinator_core.ops.dispatch_emit import research_belts, ue_mandatory_belt
    from coordinator_core.ops.dispatch_emit.research_belt_gate_op import ANSWERS_DIR, FOUND_FILE, _gate

    run_id = params["run_id"]
    plan_rel, sizing_rel = params.get("plan_path"), params.get("sizing_path")
    if bool(plan_rel) == bool(sizing_rel):
        return None
    writes = [w for w in (params.get("writes") or ()) if w.strip()]
    if sizing_rel:
        plan_rel = _sizing_plan_edge(root, sizing_rel)
        if not plan_rel and not writes:
            record = record_dir(root, run_id)
            writes = _recorded_xs_writes(root, record, _refire_prior(record, None))
    plan_text: Optional[str] = None
    if plan_rel:
        commit_sizing_rel = (
            _sizing_file(root, sizing_rel or params.get("commit_sizing_path")) or _recorded_sizing_rel(root, run_id)
        )
        if commit_sizing_rel:
            named_plan = _sizing_named_plan(root, plan_rel, commit_sizing_rel)
            if named_plan != plan_rel:
                plan_rel, plan_parse = named_plan, None
        plan_path = contained_path(root / plan_rel, [root])
        if plan_path is None or not plan_path.is_file():
            return None
        if resolved is not None:
            resolved["plan_rel"] = plan_rel
        plan_text = plan_parse.plan_text if plan_parse is not None else plan_path.read_text(encoding="utf-8")
        sizing_rel = _run_sizing_rel(commit_sizing_rel, plan_text)
        raw_rows = plan_parse.raw_by_id.values() if plan_parse is not None else load_rows(plan_text).rows
        writes.extend(
            w for row in raw_rows if isinstance(row, dict) and isinstance(row.get("writes"), list)
            for w in row["writes"] if isinstance(w, str) and w.strip()
        )
    estimate = (_run_sizing(root, sizing_rel) or {}).get("estimate")
    tshirt = estimate.get("tshirt") if isinstance(estimate, dict) else None
    slot = research_belts.SLOT_PRE_PLANNING
    providers = [
        p for p in research_belts.resolve(slot, root, writes=writes)["providers"]
        if research_belts.size_allows(p, tshirt)
    ]
    if not providers and slot not in ue_mandatory_belt.mandatory_slots(root, tshirt, writes):
        return None
    belt_dir = root / record_homes.home_rel("warp") / run_id
    answered_before_stage = (belt_dir / FOUND_FILE).is_file() and (belt_dir / ANSWERS_DIR).is_dir()
    return _gate({
        "run_id": run_id, "slot": slot, "sizing": sizing_rel, "tshirt": tshirt, "writes": writes,
        "providers": providers, "answers": bool(params.get("research_belt_answers")) or answered_before_stage,
        "plan_text": plan_text,
    }, repo_root=root)


def _publish_run_basis(run_dir: Path, root: Path, run_id: str) -> None:
    """Publish the staged providers' corpus basis to the run level on a fresh stage and on re-entry; a failure never changes the reply."""
    try:
        from coordinator_core.ops.dispatch_emit import research_belt_gate_op as _belt_gate

        _belt_gate.ensure_run_basis(run_dir, root)
    except Exception:  # noqa: BLE001 -- the stage reply stands
        logging.getLogger(__name__).warning("ensure_run_basis failed for run %s", run_id, exc_info=True)


#: The stage reply key carrying why an XS stage left the run's staged prompts as they were.
PROMPTS_NARROW_SKIPPED_KEY = "prompts_narrow_skipped"


def _narrow_xs_prompts(params: dict, root: Path, run_id: str) -> Optional[str]:
    """On an XS-arm stage (a `sizing_path` of an XS sizing, no `plan_path`), drop the run's staged prompts its own
    script cannot reach. Any other arm changes nothing. Returns why nothing could be judged, never refuses."""
    sizing_rel = params.get("sizing_path")
    if not sizing_rel or params.get("plan_path"):
        return None
    try:
        if resolve_arm(load_sizing(root, sizing_rel)) != ARM_XS:
            return None
        prompts = record_dir(root, run_id) / "prompts"
    except (SizingFireRefused, OSError, ValueError, KeyError):
        return None  # the stage judges the sizing and the run id itself
    from coordinator_core.ops.dispatch_emit import xs_prompt_scope

    try:
        script = (root / RUN_DIR_ROOT / f"{run_id}.workflow.mjs").read_text(encoding="utf-8")
        xs_prompt_scope.narrow_published(prompts, script)
    except (OSError, UnicodeDecodeError) as exc:
        return f"run script unreadable: {type(exc).__name__}: {exc}"
    return None


@_in_sizing_memo
def _run_ask_stage(params: dict, repo_root: Optional[Path]) -> dict:
    if repo_root is None:
        return {"error": "dispatch.ask_stage requires repo_root"}
    refusal = validate_params("dispatch.ask_stage", params, _PARAMS)
    if refusal is not None:
        return refusal
    writes = params.get("writes") or []
    run_id = params["run_id"]
    root = main_worktree_root(Path(repo_root))
    try:
        from coordinator_core.ops.dispatch_emit import ask_staged_prompts

        ask_staged_prompts.verify(record_dir(root, run_id))
    except ask_staged_prompts.StagedBodyRefused as exc:
        return {"error": str(exc)}
    except ValueError:
        pass  # a run id with no record dir stages nothing to verify; the stage refuses it below
    narrow_skipped = _narrow_xs_prompts(params, root, run_id)
    if params.get("materialise_wave") is not None:
        try:
            return {"materialised": materialise_briefs(root, run_id, int(params["materialise_wave"]))}
        except (ValueError, OSError) as exc:
            return {"error": f"materialise_wave: {exc}"}
    park_source = _consume_park_marker(root, run_id)
    if park_source is not None:
        stamp_run_stage(root, run_id, "halted")
        plan_path = params.get("plan_path") or None
        if not plan_path:
            run_dir = record_dir(root, run_id)
            if halted_run._sized_xs_writes(run_dir, halted_run._record_sizing(run_dir)) is not None:
                park_source = {**park_source, SIZED_XS_FIELD: True}
        return {PARKED_REPLY_KEY: STOP_AFTER_PLAN, "plan_path": plan_path, PARK_SOURCE_REPLY_KEY: park_source}
    digest = ask_stage_receipt.params_digest(params)
    plan_parse: Optional[_PlanParse] = None
    with leg("preflight"):
        spine_sha = _spine_sha(root, params.get("plan_path") or None)
    try:
        prior_dir = record_dir(root, run_id)
    except ValueError:
        prior_dir = None
    if prior_dir is not None:
        from coordinator_core.ops.dispatch_emit import run_test_targets

        supplied = run_test_targets.read([prior_dir])
        if supplied:
            # invariant: a target supplied after the last stage re-stages the run instead of replaying its receipt.
            digest = ask_stage_receipt.params_digest({**params, "supplied_test_targets": supplied})
    slot_granted: Optional[frozenset[str]] = None
    slot_sha = ""
    order_entries: Optional[list[str]] = None
    if prior_dir is not None:
        with leg("preflight"):
            slot_granted, slot_sha, order_entries = _slot_order_inputs(
                root, params, run_id, params.get("session_id") or None
            )
            recorded = ask_stage_receipt.landed(
                prior_dir, digest, spine_sha, slot_sha=slot_sha, order_entries=order_entries
            )
            if (
                recorded is not None
                and not _recorded_misses_resume_rows(prior_dir, params.get("only_rows"))
                and not _recorded_stages_parked_row(prior_dir, root, run_id)
            ):
                _publish_run_basis(prior_dir, root, run_id)
                again = {"manifest_handle": recorded, ask_stage_receipt.ALREADY_STAGED_KEY: True}
                held_again = _held_in(_recorded_manifest(prior_dir))
                if held_again:
                    again[MERGE_HELD_KEY] = held_again
                refused = _restore_staged_set_asides(root, run_id, prior_dir, params)
                if refused:
                    again[SET_ASIDE_REPORTS_KEY] = refused
                _, again_twin = reply_sidecar.handle_and_twin(root, prior_dir / "manifest.json", source_receipt=again)
                if again_twin is not None:
                    again["twin_path"] = again_twin
                return again
            running = ask_stage_receipt.in_flight(prior_dir, digest)
            if running is not None:
                return {ask_stage_receipt.STAGE_IN_FLIGHT_KEY: running}
            if ask_stage_receipt.partial(prior_dir):
                return {
                    "error": f"{STAGE_RECEIPT_MISSING}: manifest.json landed for run {run_id} with no matching "
                    "stage receipt. Reconcile the run; nothing was written."
                }
            # Replies above write nothing; the run-stage heartbeat starts only once the call proceeds.
            stamp_plan_phase(root, run_id)
            try:
                touch_run_activity(prior_dir)
            except (ValueError, OSError):
                pass
            parsed: list = []
            escaping = _escaping_write_refusal(
                root, params.get("plan_path") or None, params.get("only_rows"), parse_out=parsed
            )
            if parsed:
                plan_parse = parsed[0]
            if escaping is not None:
                return {"error": escaping}
        try:
            cancelled = run_cancel.cancelled_refusal(prior_dir)
        except ValueError:  # a corrupt marker is not a cancel; the claim below handles the run as before
            cancelled = None
        if cancelled is not None:
            return {"error": cancelled}
        prior_dir.mkdir(parents=True, exist_ok=True)
        try:
            with leg("claim"):
                claimed = ask_stage_receipt.claim(prior_dir, digest)
        except ask_stage_receipt.ClaimCreateStalled as exc:
            return {"error": f"{STAGE_CLAIM_STALLED}: {exc}. Nothing was staged; re-fire the ask."}
        if not claimed:
            # A racing claim of other params has no matching digest, so `in_flight` is None; the key still answers.
            return {ask_stage_receipt.STAGE_IN_FLIGHT_KEY: ask_stage_receipt.in_flight(prior_dir, digest) or {}}
    stamp = None
    family_report: dict = {}
    target_reasons: dict = {}
    gate_hashes: dict = {}
    set_aside_problems: list = []
    ledger_retired = params.get("retired_rows") if params.get("ledger_resume") is True else None
    try:
        with leg("research_belt"):
            belt, belt_plan = None, {}
            if prior_dir is not None:
                belt = _pre_stage_research_belt(root, params, plan_parse, belt_plan)
                belt = _auto_answer_belt(root, run_id, params, plan_parse, belt, belt_plan.get("plan_rel"))
        if belt is not None and belt.get("verdict") != "ok":
            if belt.get("verdict") != "research_leg":
                _end_refused_run(root, run_id)
            return _belt_refusal(root, run_id, params, belt)
        staged_manifest = stage(
            root,
            family_report=family_report,
            target_reasons=target_reasons,
            gate_hashes=gate_hashes,
            run_id=run_id,
            plan_rel=params.get("plan_path") or None,
            sizing_rel=params.get("sizing_path") or None,
            writes=writes,
            gated=[g for g in (params.get("gated") or []) if isinstance(g, dict)],
            cross_repo_approved=bool(params.get("cross_repo_approved")),
            session_id=params.get("session_id") or None,
            commit_sizing_rel=params.get("commit_sizing_path") or None,
            only_rows=params["only_rows"] if params.get("only_rows") is not None else None,
            claim_register_rows=bool(params.get("claim_register_rows")),
            pivot_resume=bool(params.get("pivot_resume")),
            kept_rows=params["kept_rows"] if params.get("kept_rows") is not None else None,
            retired_rows=ledger_retired or None,
            prime_review=params.get("prime_review") if ledger_retired else None,
            ledger_resume=bool(ledger_retired),
            plan_parse=plan_parse,
            slot_granted=slot_granted,
            review_only=bool(params.get("review_only")),
            set_aside_problems=set_aside_problems,
        )
        if ledger_retired:
            spine_sha = _spine_sha(root, params.get("plan_path") or None)
        if params.get("plan_path"):
            with leg("stamp"):
                stamp = stamp_plan_executing(root, params["plan_path"])
        with leg("receipt"):
            source_receipt = {"research_belt": belt} if belt is not None else {}
            handle, twin_rel = reply_sidecar.handle_and_twin(
                root, record_dir(root, run_id) / "manifest.json", source_receipt=source_receipt
            )
            ask_stage_receipt.write(
                record_dir(root, run_id), digest, handle, spine_sha, gate_text_sha256=gate_hashes,
                slot_sha=slot_sha, order_entries=order_entries,
                test_selection=target_reasons,
            )
        engine_identity.append_stage_start_receipt(root, run_id, "ask_stage")
        if prior_dir is not None:
            _publish_run_basis(prior_dir, root, run_id)
    except StageWaiting as exc:
        if prior_dir is not None and ask_stage_receipt.partial(prior_dir):
            ask_stage_receipt.vouch_gate(root, prior_dir)
        wait = exc.wait
        return {
            PARKED_REPLY_KEY: STAGE_WAIT_PARKED,
            "plan_path": params.get("plan_path") or None,
            "waiting": {
                "blockers": wait["blockers"],
                "deadline": wait["deadline"],
                "last_activity": wait.get("last_activity") or {},
            },
            "remedy": f"A blocker with old last activity known dead: {release_remedy(wait['blockers'])}.",
        }
    except JointLandStarted as exc:
        if prior_dir is not None and ask_stage_receipt.partial(prior_dir):
            ask_stage_receipt.vouch_gate(root, prior_dir)
        _end_refused_run(root, run_id)
        return {"joint_land": exc.receipt, "applied": exc.applied, "plan_path": params.get("plan_path") or None}
    except (AskStageError, SizingFireRefused, reply_sidecar.ReplySidecarError) as exc:
        if prior_dir is not None and ask_stage_receipt.partial(prior_dir):
            ask_stage_receipt.vouch_gate(root, prior_dir)
        if not getattr(exc, "owed_em_ids", None):  # an owed handback continues the run: its token and claim stay
            _end_refused_run(root, run_id)
        reply = {"error": str(exc)}
        if getattr(exc, "owed_em_ids", None):
            reply["owed_em_ids"] = exc.owed_em_ids
            reply["owed_plan"] = exc.plan_path
            if getattr(exc, "em_owed", None):
                reply["em_owed"] = exc.em_owed
            if getattr(exc, "owed_memo_rows", None):
                reply["owed_memo_rows"] = exc.owed_memo_rows
        if getattr(exc, "gated_rows", None):
            reply["gated_rows"] = exc.gated_rows
            reply["owed_plan"] = exc.plan_path
        if getattr(exc, "criterion_blocking_drops", None):
            reply["criterion_blocking_drops"] = exc.criterion_blocking_drops
            reply["owed_plan"] = exc.plan_path
        return reply
    finally:
        if prior_dir is not None:
            with leg("release"):
                ask_stage_receipt.release(prior_dir)
    reply = {"manifest_handle": handle, **family_report, **source_receipt}
    held_merge = _held_in({"dropped_writes": staged_manifest.dropped_writes})
    if held_merge:
        reply[MERGE_HELD_KEY] = held_merge
    if narrow_skipped:
        reply[PROMPTS_NARROW_SKIPPED_KEY] = narrow_skipped
    if set_aside_problems:
        reply[SET_ASIDE_REPORTS_KEY] = set_aside_problems
    if twin_rel is not None:
        reply["twin_path"] = twin_rel
    if stamp is not None and stamp["outcome"] != "unchanged":
        reply[PLAN_EXECUTING_STAMP_KEY] = stamp
    return reply
