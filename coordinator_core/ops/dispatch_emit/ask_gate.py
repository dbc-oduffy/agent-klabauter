"""dispatch.ask_gate handler: one sizing in, an arm to run or a halt (room, touchpoint, refusal) out.

Reads the sizing; at M+ with no halt it mints the baton record in-process (a write). An unfired
plan on disk with rows still to run rides the verdict as `resume_plan` and `resume_rows`.

Every verdict carries the sizing's `design_route` payload when one is recorded. The gate never
halts on it: a canvas route with no recorded approval arms (plan authored first) and
`ask_stage.stage` refuses it with a `design-review:` reason, so the halt falls after plan and
before stage.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import importlib.util
import json
import os
import re
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import Any, Iterator, Mapping, Optional, Sequence

from coordinator_core.frontmatter.yaml_load import safe_load as _yaml_safe_load
from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.warp_fire import fire_command
from coordinator_core.ops.dispatch_emit import closure_recovery as _closure_recovery
from coordinator_core.ops.dispatch_emit import design_route
from coordinator_core.ops.dispatch_emit import stage_family as _stage_family
from coordinator_core.ops.dispatch_emit.ask_exclusions import excluded_paths

from coordinator_core.ops.dispatch_emit.ask_contract import (
    ALL_LANDED_HALT_KIND,
    HALT_MISALIGNED,
    HALT_REFUSAL,
    HALT_RESEARCH,
    HALT_ROOM,
    HALT_SPLIT,
    HALT_TOUCHPOINT,
    LEG_REFUSE,
    UNCLAIMED_ROWS_HALT_KIND,
    RESEARCH_HANDBACK_ROUTE,
    research_is_bounded_single_write,
    LEDGER_DERIVED_ROW_PREFIX,
    RESUME_LEDGER_ARM_FIELD,
    RESUME_LEDGER_CARRIED_MET_FIELD,
    RESUME_LEDGER_CREDITED_FIELD,
    RESUME_LEDGER_EM_DONE_FIELD,
    RESUME_LEDGER_DERIVED_FIELD,
    RESUME_LEDGER_EM_DISCHARGED_FIELD,
    RESUME_LEDGER_HALT_SHA_FIELD,
    RESUME_LEDGER_KIND_FIELD,
    RESUME_LEDGER_LEG_FIELD,
    RESUME_LEDGER_NOTES_FIELD,
    RESUME_LEDGER_PIVOT_FIELD,
    RESUME_LEDGER_REMAINING_FIELD,
    RESUME_LEDGER_REVISED_FIELD,
    RESUME_LEDGER_LANDED_MET_BY_FIELD,
    RESUME_LEDGER_LANDED_MET_BY_WIRED_FIELD,
    PARKED_REPLY_KEY as _PARKED_REPLY_KEY,
    RESUME_LEDGER_SINCE_HALT_SHAS_FIELD,
    RESUME_LEDGER_SINCE_SHA_FIELD,
    RESUME_LEDGER_UNCLAIMED_FIELD,
    RESUME_LEDGER_UNSERVED_FIELD,
    RESUME_LEDGER_UNLANDED_FIELD,
    UNCHANGED_SINCE_HALT_REASON,
    RESUMED_RUN_ID_KEY,
    RUN_OUTCOME_FILE,
    GateVerdict,
    halt_carries_pivot,
    read_run_outcome,
    record_dir,
    stamp_plan_phase,
    touch_run_activity,
    write_run_baton,
    rulable_ids,
    size_misaligned,
)
from coordinator_core.ops.sizing_verbatim_citation import recite_marked_paths
from coordinator_core.ops.sizing_acceptance import (
    ENGINE_SIZE_RULE,
    lacks_human_acceptance,
    sizing_acceptance_skipped,
)
from coordinator_core.ops.dispatch_emit.ask_stage import (
    PLAN_EXECUTING_STAMP_KEY,
    STAGE_WAIT_PARKED,
    AskStageError,
    StageWaiting,
    release_remedy,
    stage,
    stamp_plan_executing,
)
from coordinator_core.ops.dispatch_emit import ask_stage_receipt, reply_sidecar
from coordinator_core.ops.dispatch_emit.halt_remedy_class import remedy_or_halt
from coordinator_core.ops.dispatch_emit.request_validation import Field, validate_params
from coordinator_core.ops.dispatch_emit.sizing_fire import (
    ARM_S,
    ALL_LANDED_NO_RUN,
    ARM_M_PLUS,
    ARM_ROADMAP,
    ARM_XS,
    STATEMENT_ABSENT_PREFIX,
    COMMIT_HALT_KIND,
    RESUME_LEDGER_HALT_BLOCKING_FIELD,
    SizingFireRefused,
    collect_fire_refusals,
    effective_route,
    load_sizing,
    load_sizing_effective,
    resolve_arm,
    resumable_plan,
    set_fleet_mode_provider,
)
from coordinator_core.session.mode_resolution import resolve_mode

RESUME_EXCLUDE_FIELD = "exclude"
CHAIN_KEPT_DIFFERS_KEY = "chain_kept_differs_from_head"


def resolve_fleet_interaction_mode() -> Optional[str]:
    """`resolve_mode("interaction_mode")` as `sizing-assemble` resolves it with no flag.

    Installed as `sizing_fire`'s fleet-mode provider on import: this module is a sanctioned
    fleet-record reader, so `sizing_fire` itself stays out of the reader closure. Every module that
    reads a sizing through `load_sizing_effective` must import this one first.
    """
    return resolve_mode("interaction_mode", "sizing-assemble-cli", env=None)


set_fleet_mode_provider(resolve_fleet_interaction_mode)

_ACCEPT_TOUCHPOINTS = frozenset({"accept_sizing", "accept_exit_criterion"})
_ACCEPTED_NULL_PREFIX = "`exit_criterion.accepted`"
_ENGINE_LARGE_SIZES = ("XL", "XXL")
_PARAMS = (
    Field("sizing_path", "nonempty_str", required=True),
    Field("writes", "str_list"),
    Field("declared_writes", "str_list"),
    Field("coordination_only", "bool"),
    Field("baton", "nonempty_str"),
    Field("record", "dict"),
    Field("run_id", "nonempty_str"),
    Field("cross_repo_approved", "bool"),
    Field("session_id", "str"),
    Field("route_override_reason", "str"),
    Field("require_live_token", "bool"),
    Field("em_size", "nonempty_str"),
    Field("family", "nonempty_str"),
    Field("stage_act", "bool"),
    Field("review_only", "bool"),
    Field("gated", "list"),
    Field("chain_emit", "bool"),
    Field("target_root", "nonempty_str"),
    Field("stop_after", "nonempty_str"),
)
_RECORD_KINDS = ("exit_criterion", "xl_exit", design_route.RECORD_KIND)
_XL_PICKS = ("roadmap", "accept_multi_session", "split")
_DOC_NEW = Path(__file__).resolve().parents[3] / "coordinator" / "bin" / "coordinator-doc-new.py"


def handback_line(sizing: dict) -> str:
    """The one line a shape-routed sizing prints: topic from `name`, else a short slice of `intent`."""
    topic = str(sizing.get("name") or "").strip() or " ".join(str(sizing.get("intent") or "").split())[:60].strip()
    return (
        f"Job unclear: {topic}. Needs a PM conversation (coordinator:shape room); "
        "re-run --ask once the JTBD is stated."
    )


def unresolved_writes(root: Path, writes: Sequence[str]) -> list[str]:
    """The relative `writes` entries that name neither an existing path nor a new file under an existing directory.

    One stat pair per entry; globs and absolute paths are left to their own checks. A bare
    subproject-relative path (its subproject prefix missing) is the case this catches.
    """
    missing: list[str] = []
    for entry in writes:
        if not isinstance(entry, str) or not entry.strip():
            continue
        rel = entry.strip().replace("\\", "/")
        if any(ch in rel for ch in "*?[") or rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
            continue
        target = Path(root) / rel.rstrip("/")
        if not (target.exists() or target.parent.is_dir() or _new_descendant_resolves(Path(root), target)):
            missing.append(entry)
    return missing


def _new_descendant_resolves(root: Path, target: Path) -> bool:
    """True when `target`'s nearest existing ancestor is a directory strictly below `root` that resolves inside it.

    Stats only; creates nothing. A `..` segment or a symlink leaving the root never resolves."""
    if ".." in target.relative_to(root).parts:
        return False
    ancestor = target.parent
    while not ancestor.exists() and ancestor != root:
        ancestor = ancestor.parent
    if ancestor == root or not ancestor.is_dir():
        return False
    try:
        return ancestor.resolve().is_relative_to(root.resolve()) and ancestor.resolve() != root.resolve()
    except OSError:
        return False


RUN_TIME_FOOTPRINT_PLACEHOLDER = "<footprint authored at run time>"
"""The footprint `op._gate_sizing_at_emit` hands the gate when `--writes` is absent; it names no file, so it is never a build write."""


def _halt(kind: str, reason: str, **extra: object) -> GateVerdict:
    return GateVerdict(arm=None, halt={"kind": kind, "reason": reason, **extra})


def _research_build_split_verdict(
    repo_root: Path, sizing: Mapping, sizing_rel: str, writes: Sequence[str]
) -> GateVerdict:
    """Mint a ready research sibling and a build sibling held `after` it; the verdict fires the research run.

    Writes two derived sizings beside `sizing_rel` and mints the pair through `ask_fanout`'s `sizings` arm.
    A notebooklm source with no derivable targets halts naming them, writing nothing.
    A sizing whose ask rules out builds is refused: no build child is ever minted for it."""
    import uuid

    import yaml

    from coordinator_core.ops.dispatch_emit import ask_fanout
    from coordinator_core.ops.dispatch_emit.read_only_ask import sizing_rules_out_builds

    if sizing_rules_out_builds(sizing):
        return _refuse(f"research sizing {sizing_rel} rules out builds: it never splits a build child")
    from coordinator_core.ops.dispatch_emit.research_build_split import (
        notebooklm_targets_or_halt,
        split_plan_rel,
        split_research_build,
    )
    from coordinator_core.session import claimed_write
    from coordinator_core.session.output_tree_layout import layout_edge

    targets, missing = notebooklm_targets_or_halt(sizing["research"])
    if missing:
        return _halt(HALT_RESEARCH, missing, route=RESEARCH_HANDBACK_ROUTE)
    research_doc, build_doc = split_research_build(sizing, sizing_rel, writes)
    if targets:
        research_doc["research"]["targets"] = targets
    base = f"{sizing_rel[: -len('.yaml')] if sizing_rel.endswith('.yaml') else sizing_rel}-{uuid.uuid4().hex[:6]}"
    rels = (f"{base}-research.yaml", f"{base}-build.yaml")
    for rel, doc in zip(rels, (research_doc, build_doc)):
        # The fan-out requires a plan edge. A sizing with none gets the path coordinator-doc-new will
        # mint for that slice's own stem, in the layout the repo's docs/plans uses (`layout_edge`).
        if not (isinstance(doc.get("plan"), str) and doc["plan"].strip()):
            doc["plan"] = layout_edge(str(repo_root), split_plan_rel(rel))
    for rel, doc in zip(rels, (research_doc, build_doc)):
        claimed_write.create_exclusive(
            Path(repo_root) / rel, yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)
        )
    params: dict = {
        "sizings": [
            {"sizing": rels[0], "label": "research", "ids": ["research"], "writes": []},
            {"sizing": rels[1], "label": "build", "ids": ["build"], "blocked_by": ["research"],
             "writes": [str(w) for w in build_doc.get("writes", ())]},
        ],
        "edges_from": "blocked_by",
    }
    reply = ask_fanout.fanout(params, Path(repo_root))
    if reply.get("exit_code"):
        for rel in rels:
            (Path(repo_root) / rel).unlink(missing_ok=True)
        return _refuse(str(reply.get("error") or "research/build split refused"))
    by_label = {r["label"]: r for r in reply["runs"]}
    ready_ids = {r["run_id"] for r in reply["ready"]}
    research_run, build_run = by_label["research"], by_label["build"]
    split = {
        "parent_id": reply["parent_id"],
        "research": {
            "run_id": research_run["run_id"], "sizing": rels[0],
            "status": "ready" if research_run["run_id"] in ready_ids else "after",
        },
        "build": {
            "run_id": build_run["run_id"], "sizing": rels[1],
            "status": "ready" if build_run["run_id"] in ready_ids else "after",
            "after": list(build_run.get("after", ())),
        },
    }
    return _halt(
        HALT_RESEARCH,
        f"research sizing {sizing_rel} also asks for a build: split into research run {split['research']['run_id']} "
        f"and build run {split['build']['run_id']}, held after it",
        route=RESEARCH_HANDBACK_ROUTE,
        fire=reply["fire"],
        split=split,
    )


_run_landed_sha = _closure_recovery.run_landed_sha


def _landed_run_stop(root: Path, run_id: str) -> Optional[GateVerdict]:
    """The `refusal` halt with a `landed` exit when `run_id` is already recorded landed, else None.

    A refire of a landed run re-enters no leg: the halt carries `landed_sha` and spawns nothing."""
    from coordinator_core.ops.dispatch_emit import halt_refire

    sha = _run_landed_sha(root, run_id)
    if sha is None:
        return None
    reason = f"run {run_id} already landed at {sha[:12]}: a refire has nothing to run"
    return _halt(
        HALT_REFUSAL, reason, landed_sha=sha,
        next_action=halt_refire.exit_next_action(
            reason=reason, route=halt_refire.ROUTE_LANDED,
            call=f"dispatch.record_halted_run_landed {{run_id: {run_id}, sha: {sha}}}",
        ),
    )


def _credit_split_predecessors(root: Path, sizing_rel: str) -> list[str]:
    """Credit the research slice run a split minted when a refire already landed its sizing's work.

    Gated sizing `sizing_rel` is a split build slice held `after` a research slice run that never ran: when
    another run bound to that research slice sizing landed, the minted run is recorded landed under it
    (`dispatch.record_halted_run_landed` `landed_under`) and its sibling status closes through
    `run_close.sibling_release`, the one release path. Returns the credited run ids; a missing record,
    a still-running predecessor or a refused credit credits nothing."""
    if not Path(sizing_rel).stem.endswith("-build"):
        return []
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract
    from coordinator_core.ops.dispatch_emit import halted_run_landed, run_close
    from coordinator_core.session import claimed_write

    norm = Path(sizing_rel).as_posix()
    warp = root / Path(contract.parent_record_rel("x")).parents[1]
    credited: list[str] = []
    for rec in sorted(warp.glob("*/parent.json")):
        data = run_close._read_json(rec)
        try:
            parent = contract.ParentRecord.from_json(data) if data else None
        except (ValueError, KeyError, TypeError):
            continue
        by_id = {r.run_id: r for r in parent.runs} if parent else {}
        for run in by_id.values():
            if run.slice_sizing != norm:
                continue
            for pred_id in run.after:
                pred = by_id.get(pred_id)
                if pred is None or _run_landed_sha(root, pred_id):
                    continue
                other = _newest_run_binding(root, pred.slice_sizing, pred_id)
                sha = _run_landed_sha(root, other) if other else None
                if not sha:
                    continue
                reply = halted_run_landed._handler(
                    {"run_id": pred_id, "sha": sha, "landed_under": other}, root
                )
                if reply.get("ok"):
                    own = root / contract.status_rel(pred_id)
                    if not own.exists():
                        claimed_write.replace_text(
                            own,
                            json.dumps({"status": contract.STATUS_RUNNING, "parent_id": parent.parent_id}, sort_keys=True)
                            + "\n",
                        )
                    run_close.sibling_release(root, pred_id, sha)
                    credited.append(pred_id)
    return credited


def _credit_evidenced_predecessors(root: Path, run_id: Optional[str]) -> list[str]:
    """Close the sibling status of each chain predecessor of `run_id` that is positively landed, without refiring it.

    A predecessor whose landed marker names an ancestor of HEAD (`closure_recovery.predecessor_landed`) but whose
    sibling status is not `landed` is recorded landed through `run_close.sibling_release`, the one release path,
    which frees the successors held `after` it. Returns the credited run ids; an unreadable record credits nothing."""
    if not run_id:
        return []
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract
    from coordinator_core.ops.dispatch_emit import run_close
    from coordinator_core.session import claimed_write

    evidence = _closure_recovery.closure_evidence(root, run_id)
    if not evidence.landed_predecessors:
        return []
    parent = run_close._read_json(record_dir(root, run_id) / "parent.json")
    parent_id = parent.get("parent_id") if isinstance(parent, dict) else None
    credited: list[str] = []
    for pred_id in evidence.landed_predecessors:
        sha = _closure_recovery.predecessor_landed(root, pred_id)
        if sha is None:
            continue
        own = root / contract.status_rel(pred_id)
        status = run_close._read_json(own) if own.exists() else None
        if isinstance(status, dict) and status.get("status") == contract.STATUS_LANDED:
            continue
        if not own.exists():
            claimed_write.replace_text(
                own, json.dumps({"status": contract.STATUS_RUNNING, "parent_id": parent_id}, sort_keys=True) + "\n",
            )
        run_close.sibling_release(root, pred_id, sha)
        credited.append(pred_id)
    return credited


class _NoInRunRemedy(Exception):
    """A refusal whose cause the gate cannot repair in-run: the halt then names it."""


def no_research_block_message(sizing_rel: str) -> str:
    """The refusal naming both remedies for a research-routed sizing that carries no research block."""
    return (
        f"sizing {sizing_rel} has no research block (closing a research run removes it); "
        "for more research set one with sizing-assemble --amend-research --research-class, "
        "or re-route with sizing-assemble --amend-route"
    )


def _refuse(reason: str, **extra: object) -> GateVerdict:
    """The `refusal` verdict for `reason`, after the in-run remedy found no clearance; every gate refusal goes through here.

    A refusal naming a defect in the sizing's own fields has no engine repair: the try fails and the verdict
    carries `reason` unchanged. A transient cause (a held lock) is cleared by `_clear_held_lock`.
    """
    def attempt(n: int) -> GateVerdict:
        raise _NoInRunRemedy(reason)

    return remedy_or_halt(HALT_REFUSAL, attempt, lambda failures: _halt(HALT_REFUSAL, reason, **extra))


def _clear_held_lock(root: Path, target: Path) -> Optional[GateVerdict]:
    """None when `target`'s RMW lock is free, or frees within `GATE_LOCK_WAIT_SECS`; else the `refusal` verdict."""
    held = _held_lock_refusal(root, target)
    if held is None:
        return None

    deadline = time.monotonic() + GATE_LOCK_WAIT_SECS

    def attempt(n: int) -> None:
        time.sleep(GATE_LOCK_POLL_SECS)
        again = _held_lock_refusal(root, target)
        if again is not None:
            raise _NoInRunRemedy(again)

    return remedy_or_halt(
        HALT_REFUSAL, attempt, lambda failures: _halt(HALT_REFUSAL, held),
        cleared=lambda failures: time.monotonic() < deadline,
    )


#: Longest the gate waits on any file lock it takes itself; the gate's whole budget is 500ms.
GATE_LOCK_WAIT_SECS = 0.2
GATE_LOCK_POLL_SECS = 0.05


def _held_lock_refusal(root: Path, target: Path) -> Optional[str]:
    """The refusal naming `target` and its lock holder when another process holds `target`'s RMW lock, else None.

    One non-blocking try on the lock sidecar `locked_rmw` keys for `target`: never waits, takes no
    lock past the probe. The holder is the sidecar's metadata when the holder wrote any (a `held_lock`
    holder does; a `locked_rmw` holder does not, and reads "holder unknown").
    """
    from coordinator_core import locked_write as lw

    try:
        lock_path = lw._lock_dir(root) / f"{lw._lock_key(target)}.lock"
    except (RuntimeError, OSError):
        return None  # no git common dir: `locked_rmw` refuses the same root itself
    flags = os.O_CREAT | (os.O_WRONLY if lw._FCNTL_AVAILABLE else os.O_RDWR)
    try:
        fd = os.open(str(lock_path), flags, 0o600)
    except OSError:
        return None
    try:
        if lw._plat_try_lock(fd):
            lw._plat_unlock(fd)
            return None
    except OSError:
        return None
    finally:
        os.close(fd)
    return (
        f"lock held on {target.as_posix()} (held by: {lw._describe_holder(lock_path)}); "
        f"the gate does not wait on a held lock. Retry once the holder finishes."
    )


@functools.cache
def _load_doc_new():
    spec = importlib.util.spec_from_file_location("coordinator_doc_new_for_ask_gate", _DOC_NEW)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _design_scope(sizing: dict, writes: Sequence[str]) -> list[str]:
    """The paths the gate can see: the scouted writes plus each acceptance row's writes."""
    scope = [w for w in writes if isinstance(w, str) and w.strip()]
    for row in sizing.get("acceptance_rows") or []:
        if isinstance(row, dict):
            scope += [w for w in row.get("writes") or [] if isinstance(w, str) and w.strip()]
    return list(dict.fromkeys(scope))


_FAMILY_LINE = re.compile(r"^family:[ \t]*(.*?)[ \t]*$")
_STATUS_LINE = re.compile(r"^status:")


def _stamp_family(root: Path, sizing_rel: str, family: str) -> Optional[str]:
    """Write `family` as the sizing's top-level key; the refusal reason, else None.

    `claude` is the absent default and stamps nothing, but still conflicts with a recorded non-claude
    family. A sizing not on disk is left to the arm verdict's own refusal.
    """
    try:
        wanted = _stage_family.resolve(family)
    except ValueError as exc:
        return str(exc)
    from coordinator_core.locked_write import MutateAbort, locked_rmw
    from coordinator_core.ops.dispatch_emit.requirements_ledger import LedgerRefused, _sizing_path

    try:
        target = _sizing_path(root, sizing_rel)
    except (LedgerRefused, SizingFireRefused):
        return None
    if not target.is_file():
        return None
    crlf = b"\r\n" in target.read_bytes()
    conflict: list = []

    def mutate(text: str) -> str:
        lines = text.split("\n")
        status_at = None
        for i, line in enumerate(lines):
            if _STATUS_LINE.match(line) and status_at is None:
                status_at = i
            m = _FAMILY_LINE.match(line)
            if m:
                recorded = m.group(1).strip("'\"")
                if recorded != wanted and (recorded or wanted != _stage_family.FALLBACK):
                    conflict.append(recorded)
                raise MutateAbort()
        if wanted == _stage_family.FALLBACK:
            raise MutateAbort()
        new_line = f"family: {wanted}"
        if status_at is not None:
            lines.insert(status_at + 1, new_line)
        elif lines and lines[-1] == "":
            lines.insert(len(lines) - 1, new_line)
        else:
            lines.append(new_line)
        out = "\n".join(lines)
        return out.replace("\n", "\r\n") if crlf else out

    try:
        locked_rmw(target, mutate, repo_root=root)
    except MutateAbort:
        pass
    if conflict:
        return (
            f"the ask names family {wanted} but the sizing's top-level family is {conflict[0] or 'empty'}; "
            "the sizing's own key governs: drop the family arg or edit the sizing's family and refire"
        )
    return None


def gate(
    repo_root: Path,
    sizing_rel: str,
    *,
    writes: Sequence[str] = (),
    baton: Optional[str] = None,
    mint_design_rows: bool = False,
    landed_sink: Optional[list] = None,
    run_id: Optional[str] = None,
    kept_sink: Optional[list] = None,
    phase_sink: Optional[list] = None,
    held_sink: Optional[list] = None,
    reasons_sink: Optional[list] = None,
    em_size: Optional[str] = None,
    family: Optional[str] = None,
    declined_sink: Optional[list] = None,
) -> GateVerdict:
    """Arm for the sizing at `sizing_rel`, or the single halt that stops it, naming every cause.

    `family` (the ask's executing family) is stamped as the sizing's top-level `family` before the arm is
    judged; an unknown value, or one differing from a family the sizing already records, refuses naming it.

    `kept_sink`, when given, receives `(kept row ids, kept_run)` for a row resume that keeps rows.
    `held_sink`, when given, receives the resume's `ResumePlan.held` on the row and the ledger resume alike.
    `reasons_sink` likewise receives `ResumePlan.not_run_reasons`.

    `baton` (repo-relative) goes to the mint at M+, which owns the baton checks; XS carries it when it
    is this sizing's own (never in `GateVerdict.baton`) and refuses any other; S and roadmap mint no
    baton, so they refuse one. A non-halted verdict carries the design-registry brief for the
    sizing's scope; a malformed registry with a non-empty scope halts `registry-unparseable`.
    `mint_design_rows` (a run-bound call) also appends one design row per hit to the register.
    `landed_sink`, when given, receives the row resume's `ResumePlan.landed_open`.
    `phase_sink`, when given, receives one `phase_ledger.resume_phases` dict for a resume verdict.
    `run_id` (a run-bound call) carries the run's and its `resumed_from` predecessor's live (unretracted)
    revise notes into `resume_ledger` and the run's requirements view, and refuses nothing on notes.
    """
    from coordinator_core import design_registry as dr
    from coordinator_core.ops.dispatch_emit import design_conformance as dc

    root = Path(repo_root)
    if family:
        family_refusal = _stamp_family(root, sizing_rel, family)
        if family_refusal:
            return _refuse(family_refusal)
    route_payload = None
    sizing = None
    try:
        sizing = load_sizing(root, sizing_rel)
        scope = _design_scope(sizing, writes)
        route_payload, _ = design_route.read(sizing, sizing_rel)
    except SizingFireRefused:
        scope = []
        sizing = None
    hits, error = dr.lookup(root, scope) if scope else ([], None)
    canvas = _canvas_hits(root, sizing, hits or []) if sizing is not None and not error else []
    registry = dr.registry_path(root)
    try:
        shown = registry.relative_to(root.resolve()).as_posix()
    except ValueError:
        shown = None
    if error:
        return replace(_refuse(f"{error}: repair {shown or registry}"), design_route=route_payload)
    verdict = _arm_verdict(
        root, sizing_rel, writes=writes, baton=baton, landed_sink=landed_sink, run_id=run_id, kept_sink=kept_sink,
        phase_sink=phase_sink, held_sink=held_sink, reasons_sink=reasons_sink, em_size=em_size,
        declined_sink=declined_sink,
    )
    if route_payload is not None and verdict.design_route is None:
        verdict = replace(verdict, design_route=route_payload)
    if verdict.halt is not None or not (scope or canvas):
        return verdict
    registry_rel = shown if registry.is_file() else None
    brief = dc.brief_text(hits or [], registry_rel) if scope else ""
    if canvas:
        brief = "\n\n".join(part for part in (brief, _canvas_brief(canvas, registry_rel)) if part)
    minted = list(hits or []) + canvas
    if mint_design_rows and minted:
        dc.mint_rows(root, sizing_rel, minted)
    return replace(verdict, design_brief=brief) if brief else verdict


def _canvas_hits(root: Path, sizing: dict, hits: list) -> list:
    """Hits for canvas boards the sizing names that no registry entry carries.

    A board counts as registered when any entry of the whole registry names it, scope-matched or not.
    """
    from coordinator_core import design_registry as dr

    texts = [str(sizing.get("intent") or "")]
    for row in (sizing.get("requirement_register") or {}).get("rows") or []:
        if isinstance(row, dict):
            texts.append(str(row.get("source_text") or ""))
    entries, _ = dr.load(root)
    known = {m.group(1) for h in hits if (m := dr.ARTIFACT_URL_RE.search(str(h.get("board_url") or "")))}
    known |= {m.group(1) for e in entries or [] if (m := dr.ARTIFACT_URL_RE.search(str(e.get("board") or "")))}
    out: list = []
    for text in texts:
        for match in dr.ARTIFACT_URL_RE.finditer(text):
            if match.group(1) in known:
                continue
            known.add(match.group(1))
            out.append({
                "id": f"canvas-{match.group(1)}", "board_url": match.group(0), "artboards": [],
                "status": "unregistered", "paths": [],
            })
    return out


def _canvas_brief(canvas: list, registry_rel: Optional[str]) -> str:
    """Brief block naming each unregistered canvas board and the registration the author owes."""
    where = registry_rel or "the design registry (no registry file exists yet)"
    lines = [
        f"Unregistered canvas boards named by this sizing: register each in {where} "
        "(`id`, `board`, `artboards`, `harvest`, `sources`, `status`) and meet its design row with a "
        "senior-front-end review that writes `Board: <url>` and a `Side-by-side: <repo-relative image path>` line for it."
    ]
    lines += [f"- {hit['board_url']} (row design-registry:{hit['id']})" for hit in canvas]
    return "\n".join(lines)


HALT_PLAN_NOT_CONTINUABLE = "plan-not-continuable"
#: Plan statuses a cited plan cannot be continued from: the work it described is over.
_PLAN_ENDED_STATUSES = frozenset({"completed", "abandoned", "landed", "implemented", "superseded", "archived"})
_PLAN_STATUS_RE = re.compile(r"^status:[ 	]*['\"]?([A-Za-z_-]+)", re.MULTILINE)


def _cited_plan_continuation(repo_root: Path, sizing: Mapping, sizing_rel: str) -> "Optional[str] | GateVerdict":
    """The plan an M+ sizing's `plan:` edge cites, when the run continues it in place; a typed halt when it cannot.

    Only reached when `resumable_plan` found no rows to resume (an unreadable spine or a stopped,
    unreviewed plan), where the plan-blitz wave would otherwise scaffold and be refused because the
    sizing already cites the file. An existing plan in any live status (approved, ready, executing,
    drafts) is handed to plan-blitz as `planPath`, which revises it in place. An ended status
    (`_PLAN_ENDED_STATUSES`) halts `plan-not-continuable`; so does a missing file, but only on a refire
    (a halted run of this sizing exists), since a fresh sizing may cite the path its plan is about to
    take. None when the sizing cites nothing.
    """
    from coordinator_core.ops._path_guard import contained_path
    from coordinator_core.ops.dispatch_emit.halted_run import halted_ask_run_for

    edge = sizing.get("plan")
    if not (isinstance(edge, str) and edge.strip()):
        return None
    root = Path(repo_root)
    rel = edge.strip().replace("\\", "/")
    path = contained_path(root / rel, [root / "docs" / "plans"])
    status = None
    if path is not None and path.is_file():
        try:
            head = path.read_text(encoding="utf-8")[:4096]
        except (OSError, ValueError):
            head = ""
        found = _PLAN_STATUS_RE.search(head)
        status = found.group(1) if found else "unknown"
        if status not in _PLAN_ENDED_STATUSES:
            return rel
    elif halted_ask_run_for(root, sizing_rel) is None:
        return None
    where = f"status {status}" if status else "no such file"
    return _halt(
        HALT_PLAN_NOT_CONTINUABLE,
        f"the sizing cites {rel}, which cannot be continued ({where})",
        plan=rel,
        plan_status=status,
        next_action=(
            f"restore or re-point `plan:` of {sizing_rel} to a live plan, or remove the `plan:` edge so the run authors a fresh one, then refire"
        ),
    )


_SIZING_STEM_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-(?:[0-9a-f]{6}-\d+-)?")


def _accepted_plan_hit(repo_root: Path, sizing: dict, sizing_rel: str) -> Optional[str]:
    """Repo-relative path of an exact (slug or ask-hash) plan hit in an accepted status, else None.

    Fallback for a sizing minted before intake bound the `plan:` edge; a sizing already naming a plan is skipped.
    """
    from coordinator_core.ops.dispatch_emit.extant_work import (
        ACCEPTED_PLAN_STATUSES,
        compute_ask_hash,
        lookup_extant,
    )

    if sizing.get("plan"):
        return None
    intent = str(sizing.get("intent") or "")
    slug = _SIZING_STEM_PREFIX_RE.sub("", Path(sizing_rel).stem)
    found = lookup_extant(str(repo_root), slug, compute_ask_hash(intent) if intent else "", intent)
    for hit in found.exact:
        if hit.kind == "plan" and hit.plan_status in ACCEPTED_PLAN_STATUSES:
            return hit.path
    return _reverse_edge_plan(repo_root, sizing, sizing_rel)


def _reverse_edge_plan(repo_root: Path, sizing: dict, sizing_rel: str) -> Optional[str]:
    """Repo-relative path of the plan plan-blitz would target for the sizing's baton id, when that plan is in an
    accepted status and its `sizing_object:` names the sizing; the last in sorted path order, else None.

    Reads the baton named by the sizing and stats the dated plan paths for that id in process (`_baton_plan_paths`):
    no git spawn, no glob, no plan-tree scan.
    A sizing without a readable `baton:` yields None.
    """
    from coordinator_core.ops.dispatch_emit.extant_work import ACCEPTED_PLAN_STATUSES

    root = Path(repo_root)
    want = _fold_rel(sizing_rel)
    for path in _baton_plan_paths(root, sizing, sizing_rel):
        if _fold_rel(_plan_fm(path, "sizing_object")) == want and _fold_rel(_plan_fm(path, "status")) in ACCEPTED_PLAN_STATUSES:
            return path.relative_to(root).as_posix()
    return None


def _fold_rel(p: object) -> str:
    return str(p or "").strip().replace("\\", "/")


def _plan_fm(path: Path, key: str) -> Optional[str]:
    """One unquoted frontmatter field of `path`, None when the file or field is unreadable."""
    from coordinator_core.frontmatter.primitives import read_fm_field_unquoted, split_frontmatter

    try:
        split = split_frontmatter(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return read_fm_field_unquoted(split.fm_text, key) if split else None


_PLAN_SCAN_DAYS = 400
_LEADING_DATE_RE = re.compile(r"^\s*(\d{4})-(\d{2})-(\d{2})")


def _leading_date(*texts: object) -> "Optional[datetime.date]":
    """The first calendar date any of `texts` starts with (`YYYY-MM-DD`), else None."""
    import datetime

    for text in texts:
        found = _LEADING_DATE_RE.match(str(text or ""))
        if found:
            try:
                return datetime.date(*(int(g) for g in found.groups()))
            except ValueError:
                continue
    return None


def _baton_plan_paths(root: Path, sizing: Mapping, sizing_rel: str = "") -> "list[Path]":
    """Plan files `docs/plans/[<YYYY-MM>/]<YYYY-MM-DD>-<baton id>.md` (id: `id:` else `handoff_id:`), last in sorted order first.

    One stat per day and form, from the day before the baton's date (`created:`, else its file name's date
    prefix, else the sizing's) to tomorrow, at most `_PLAN_SCAN_DAYS` days past that date; no directory is listed.
    Empty when the sizing has no readable `baton:`, the id is not a plain token or no date is known.
    """
    import datetime

    baton = _fold_rel(sizing.get("baton"))
    if not baton or baton.startswith("/") or ":" in baton or ".." in baton.split("/"):
        return []
    baton_id = _fold_rel(_plan_fm(root / baton, "id")) or _fold_rel(_plan_fm(root / baton, "handoff_id"))
    if not baton_id or "/" in baton_id or any(c in baton_id for c in "*?[]"):
        return []
    anchor = _leading_date(_plan_fm(root / baton, "created"), Path(baton).name, Path(_fold_rel(sizing_rel)).name)
    if anchor is None:
        return []
    one_day = datetime.timedelta(days=1)
    last = min(datetime.date.today() + one_day, anchor + datetime.timedelta(days=_PLAN_SCAN_DAYS))
    plans = root / "docs" / "plans"
    found: set = set()
    day = anchor - one_day
    while day <= last:
        name = f"{day.isoformat()}-{baton_id}.md"
        for path in (plans / name, plans / name[:7] / name):
            if path.is_file():
                found.add(path)
        day += one_day
    return sorted(found, reverse=True)


def _own_stamped_plan(repo_root: Path, sizing: Mapping, sizing_rel: str) -> "Optional[str] | GateVerdict":
    """The live plan at this sizing's baton plan path that carries this sizing's own stamp, else None.

    Own means `sizing_object` == the sizing path AND `deliverable_id` == the sizing's (both non-empty). A plan
    at that path with a differing stamp is foreign and returns a `refusal` halt; an ended-status plan is
    neither adopted nor refused.
    """
    root = Path(repo_root)
    want = _fold_rel(sizing_rel)
    deliverable = _fold_rel(sizing.get("deliverable_id"))
    for path in _baton_plan_paths(root, sizing, sizing_rel):
        rel = path.relative_to(root).as_posix()
        if _fold_rel(_plan_fm(path, "status")) in _PLAN_ENDED_STATUSES:
            continue
        obj = _fold_rel(_plan_fm(path, "sizing_object"))
        stamp = _fold_rel(_plan_fm(path, "deliverable_id"))
        if want and deliverable and obj == want and stamp == deliverable:
            return rel
        return _halt(
            HALT_REFUSAL,
            f"{rel} exists at this baton's plan path but is not this sizing's own (sizing_object/deliverable_id mismatch)",
            plan=rel,
            next_action=(
                f"point the baton at a free plan path or restamp {rel} for {sizing_rel}; the run never adopts another sizing's plan"
            ),
        )
    return None


def _baton_belongs_to_sizing(repo_root: Path, sizing: dict, sizing_rel: str, baton: str) -> bool:
    """True when the sizing's `baton:` names `baton`, or the baton's `sizing_object:` names the sizing.

    Both sides compare repo-relative paths with separators folded to `/`; a missing baton file is False.
    """
    # Deferred to keep the frontmatter package off ask_gate's import path until a baton is checked.
    from coordinator_core.frontmatter.primitives import read_fm_field_unquoted, split_frontmatter

    def fold(p: object) -> str:
        return str(p or "").strip().replace("\\", "/")

    given = fold(baton)
    if given and fold(sizing.get("baton")) == given:
        return True
    if not given or given.startswith("/") or ":" in given or ".." in given.split("/"):
        return False
    target = repo_root / given
    if not target.is_file():
        return False
    split = split_frontmatter(target.read_text(encoding="utf-8"))
    owner = read_fm_field_unquoted(split.fm_text, "sizing_object") if split else None
    return fold(owner) == fold(sizing_rel)


def _newest_run_binding(repo_root: Path, sizing_rel: str, skip: Optional[str]) -> Optional[str]:
    """The newest `warp-<stem>-*` / `ask-*` run id binding `sizing_rel`, other than `skip` and any
    `orphan_pending` fire; None when there is none. A dated sizing reads its runs from `halted_run.bound_runs` and
    checks each name under both roots by exact path; an undated one scans each root once. `ask-*` dirs are
    read only when stamped on or after the sizing filename's date."""
    from pathlib import PurePosixPath

    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import orphan_adopt as oa
    from coordinator_core.ops.dispatch_emit.ask_contract import _read_json_object

    norm = PurePosixPath(sizing_rel.replace("\\", "/")).as_posix()
    stem = PurePosixPath(norm).stem
    dated = re.match(r"(\d{4})-(\d{2})-(\d{2})", stem)
    floor = "".join(dated.groups()) if dated else None
    prefix = f"warp-{stem}-"
    best: Optional[tuple[str, str, Path]] = None

    def consider(name: str, path: Path) -> None:
        nonlocal best
        if name == skip or not safe_id(name):
            return
        if name.startswith(prefix):
            stamp = name[len(prefix):]
        elif name.startswith("ask-") and floor is not None:
            stamp = name[4:]
            if stamp[:8] < floor:
                return
        else:
            return
        if len(stamp) != 22 or (best is not None and stamp <= best[0]):
            return
        if not name.startswith(prefix) and (_read_json_object(path / "run.json") or {}).get("sizing_rel") != norm:
            return
        marker = oa._read_marker(path)
        if marker and marker.get("halted") == oa.ORPHAN_PENDING:
            return
        best = (stamp, name, path)

    if floor is not None:
        from coordinator_core.ops.dispatch_emit.halted_run import bound_runs

        for name in bound_runs(Path(repo_root), norm):
            for rel in oa._ROOTS:
                path = repo_root / rel / name
                try:
                    if path.is_dir():
                        consider(name, path)
                except OSError:
                    continue
        return best[1] if best else None
    for rel in oa._ROOTS:
        try:
            with os.scandir(repo_root / rel) as it:
                for entry in it:
                    if entry.is_dir():
                        consider(entry.name, Path(entry.path))
        except OSError:
            continue
    return best[1] if best else None


#: Wall bound on the orphan lookup; past it the gate answers no orphan.
ORPHAN_LOOKUP_WALL_S = 0.4
ORPHAN_LOOKUP_TIMED_OUT = "timed_out"
_ORPHAN_INFLIGHT: dict = {}
_ORPHAN_INFLIGHT_LOCK = threading.Lock()
_ORPHAN_LOOKUP_NOTE: contextvars.ContextVar = contextvars.ContextVar("orphan_lookup_note", default=None)


@contextlib.contextmanager
def orphan_lookup_notes() -> Iterator[dict]:
    """Collect `{"orphan_lookup": "timed_out"}` into the yielded dict when a lookup inside the block answered
    no orphan because it outlived `ORPHAN_LOOKUP_WALL_S` or because an earlier lookup of the same sizing was
    still stalled: the timeout is reported, never a silent "no orphan"."""
    note: dict = {}
    token = _ORPHAN_LOOKUP_NOTE.set(note)
    try:
        yield note
    finally:
        _ORPHAN_LOOKUP_NOTE.reset(token)


def _note_orphan_lookup_timeout(repo_root: Path, sizing_rel: str, why: str) -> None:
    sink = _ORPHAN_LOOKUP_NOTE.get()
    if sink is not None:
        sink["orphan_lookup"] = ORPHAN_LOOKUP_TIMED_OUT
    print(f"orphan_lookup: {ORPHAN_LOOKUP_TIMED_OUT} for {sizing_rel} under {repo_root} ({why})", file=sys.stderr)


def _bounded_orphan_lookup(
    repo_root: Path, sizing_rel: str, run_id: Optional[str], session_id: Any
) -> Optional[tuple[str, dict]]:
    """`(newest run id, orphan verdict)` when an orphan binds the sizing; None when none does or the
    lookup outlives `ORPHAN_LOOKUP_WALL_S` (the worker is a daemon thread left to finish).

    The calling thread only starts the worker and waits: imports, `session_id` (a string or a zero-argument
    callable resolved in the worker) and every record read run in the worker, so no lock the worker holds
    can stall the caller past the wall. A lookup of the same sizing whose worker is still running answers
    None at once instead of queueing a second stalled worker. A timeout is reported through
    `orphan_lookup_notes` and stderr, never silently."""
    key = (str(repo_root), sizing_rel, run_id or "")
    box: list = []
    done = threading.Event()
    with _ORPHAN_INFLIGHT_LOCK:
        prior = _ORPHAN_INFLIGHT.get(key)
        if prior is not None and not prior.is_set():
            stalled = True
        else:
            stalled = False
            _ORPHAN_INFLIGHT[key] = done
    if stalled:
        _note_orphan_lookup_timeout(repo_root, sizing_rel, "an earlier lookup is still running")
        return None

    def work() -> None:
        try:
            from coordinator_core.ops.dispatch_emit import orphan_adopt as oa

            session = session_id() if callable(session_id) else session_id
            newest = _newest_run_binding(repo_root, sizing_rel, run_id)
            if newest is not None:
                verdict = oa.orphan_verdict(repo_root, newest, session)
                if verdict["orphaned"]:
                    box.append((newest, verdict))
        except BaseException:
            pass
        finally:
            done.set()
            with _ORPHAN_INFLIGHT_LOCK:
                if _ORPHAN_INFLIGHT.get(key) is done:
                    del _ORPHAN_INFLIGHT[key]

    try:
        threading.Thread(target=work, daemon=True).start()
    except BaseException:
        with _ORPHAN_INFLIGHT_LOCK:
            _ORPHAN_INFLIGHT.pop(key, None)
        return None
    if not done.wait(ORPHAN_LOOKUP_WALL_S):
        _note_orphan_lookup_timeout(repo_root, sizing_rel, f"no answer within {ORPHAN_LOOKUP_WALL_S}s")
        return None
    return box[0] if box else None


def _orphan_pending_halt(repo_root: Path, sizing_rel: str, run_id: Optional[str]) -> Optional[GateVerdict]:
    """None when no orphan binds the sizing, or when the gate adopted it in-run (the fire then resumes from
    the run's disk evidence); the `orphan_pending` halt naming the adopt call only when the adopt fails."""
    from coordinator_core.ops.dispatch_emit import halt_refire
    from coordinator_core.ops.dispatch_emit import orphan_adopt as oa
    from coordinator_core.session.core import resolve_session_id

    found = _bounded_orphan_lookup(repo_root, sizing_rel, run_id, lambda: resolve_session_id() or "")
    if found is None:
        return None
    newest, verdict = found
    reason = (
        f"run {newest} was orphaned by dead session {verdict['recorded_session']} at stage {verdict['stage']}: "
        "adopt it to resume from its first unreceipted stage instead of re-running the sizing"
    )
    def adopt(n: int) -> None:
        reply = oa._handler({"run_id": newest}, repo_root)
        if not reply.get("ok"):
            raise _NoInRunRemedy(f"adopt {newest}: {reply.get('reason') or reply.get('error')}")

    return remedy_or_halt(
        oa.ORPHAN_PENDING, adopt,
        lambda failures: _halt(
            oa.ORPHAN_PENDING, f"{reason} ({'; '.join(failures)})", orphan_run=newest,
            next_action=halt_refire.exit_next_action(
                reason=reason, route=halt_refire.ROUTE_ADOPT, call=oa.adopt_call(newest, repo_root)
            ),
        ),
    )


def _xs_baton_is_own(repo_root: Path, sizing_rel: str, baton: str) -> bool:
    """True when `baton` is the XS sizing's own: the one `_arm_verdict` kept, not the one it dropped."""
    try:
        return _baton_belongs_to_sizing(repo_root, load_sizing_effective(repo_root, sizing_rel), sizing_rel, baton)
    except SizingFireRefused:
        return False


HALT_NOTHING_EXECUTABLE = "nothing-executable"


def _done_unlanded_execute(repo_root: Path, sizing_rel: str, resume: Any) -> bool:
    """True when the halted predecessor of `resume` kept finished execute chunks (`kept.json`) that no commit landed."""
    from coordinator_core.ops.dispatch_emit import phase_ledger
    from coordinator_core.ops.dispatch_emit.halted_run import halted_ask_run_for, halted_run_to_resume

    root = Path(repo_root)
    try:
        pred = resume.kept_run or halted_run_to_resume(root, sizing_rel) or halted_ask_run_for(root, sizing_rel)
    except Exception:  # noqa: BLE001 -- an unresolvable predecessor is no evidence of done work
        return False
    return bool(pred and phase_ledger.derive(root, pred).get("execute"))


def _em_owed_incomplete(repo_root: Path, plan_rel: str, incomplete: Sequence[str]) -> frozenset:
    """Ids of `incomplete` rows the spine withholds because only the EM owes them; empty when the plan is unreadable."""
    from coordinator_core.ops.dispatch_emit.spine_read import EM_OWNED_REASONS, read_spine

    root = Path(repo_root)
    try:
        exclusions: list = []
        read_spine(root / plan_rel, exclusions=exclusions, keep_coded=frozenset(incomplete))
    except Exception:  # noqa: BLE001 -- an unreadable spine is the stage's refusal to name
        return frozenset()
    return frozenset(
        e["id"] for e in exclusions
        if e.get("reason") in EM_OWNED_REASONS and isinstance(e.get("id"), str) and e["id"] in set(incomplete)
    )


def _nothing_executable_halt(
    repo_root: Path, plan_rel: str, incomplete: Sequence[str], *, done_unlanded: Any = None
) -> Optional[GateVerdict]:
    """A `nothing-executable` halt when none of the bound plan's `incomplete` rows is dispatchable, else None.

    One in-process `read_spine`, the reader `ask_stage` uses, so the gate and the stage-time
    zero-dispatchable refusal agree. An unreadable plan, or a spine whose every exclusion is a memo
    close, defers to the stage. With `done_unlanded` (a callable: the halted run kept finished chunks no commit landed),
    rows only the EM owes never halt: the run resumes past execute to the commit stage."""
    from coordinator_core.ops._path_guard import contained_path
    from coordinator_core.ops.dispatch_emit.cross_repo_write_refusal import own_gate_owners, provisioned_sibling_roots
    from coordinator_core.ops.dispatch_emit.memo_rows import memo_close_only
    from coordinator_core.ops.dispatch_emit.spine_read import load_rows_memo, read_spine

    root = Path(repo_root)
    plan = contained_path(root / plan_rel, [root])
    if plan is None or not plan.is_file() or not incomplete:
        return None
    incomplete_ids = frozenset(incomplete)
    try:
        text = plan.read_text(encoding="utf-8")
        raw_by_id = {r["id"]: r for r in load_rows_memo(text).rows if isinstance(r, dict) and isinstance(r.get("id"), str)}
        exclusions: list = []
        rows = read_spine(
            plan, exclusions=exclusions, plan_text=text, keep_coded=incomplete_ids,
            cleared_gate_owners=own_gate_owners(raw_by_id.values(), root) | frozenset(provisioned_sibling_roots(raw_by_id.values(), root)),
        )
        if any(r.id in incomplete_ids for r in rows) or memo_close_only(exclusions, raw_by_id):
            return None
    except Exception:  # noqa: BLE001 -- an unreadable spine is the stage's refusal to name
        return None
    dropped = [e for e in exclusions if e.get("id") in incomplete_ids]
    if dropped and callable(done_unlanded) and done_unlanded():
        from coordinator_core.ops.dispatch_emit.spine_read import EM_OWNED_REASONS

        if all(e.get("reason") in EM_OWNED_REASONS for e in dropped):
            return None
    named = "; ".join(f"{e['id']} ({e.get('reason')}: {e.get('detail') or ''})" for e in dropped)
    from coordinator_core.ops.dispatch_emit.em_owed_halt import owed_handover

    em_owed = owed_handover(plan_rel, dropped, raw_by_id)
    return _halt(
        HALT_NOTHING_EXECUTABLE,
        f"the spine of {plan_rel} derives zero dispatchable rows" + (f": {named}" if named else ""),
        plan=plan_rel,
        rows=[{"id": e["id"], "reason": e.get("reason"), "detail": e.get("detail") or ""} for e in dropped],
        **({"em_owed": em_owed} if em_owed else {}),
    )


def _memo_lifecycle_ids(repo_root: Path, plan_rel: str, incomplete: Sequence[str]) -> frozenset:
    """Ids of `incomplete` rows the spine excludes as memo-lifecycle; empty when the plan is unreadable."""
    from coordinator_core.ops._path_guard import contained_path
    from coordinator_core.ops.dispatch_emit.spine_read import read_spine

    root = Path(repo_root)
    plan = contained_path(root / plan_rel, [root])
    if plan is None or not plan.is_file():
        return frozenset()
    try:
        exclusions: list = []
        read_spine(plan, exclusions=exclusions, keep_coded=frozenset(incomplete))
    except Exception:  # noqa: BLE001 -- an unreadable spine is the stage's refusal to name
        return frozenset()
    return frozenset(e["id"] for e in exclusions if e.get("reason") == "memo-lifecycle" and isinstance(e.get("id"), str))


def _closure_scoped_resume(repo_root: Path, resume: Any, run_id: Optional[str]) -> "tuple[Any, Optional[GateVerdict]]":
    """`(resume, landed exit halt)`: the row resume scoped to the rows still owed per the bound run's closure evidence.

    Rows evidenced landed leave `resume.incomplete` and memo-close rows stay out; an EM note
    never narrows it (only `workflow.revise order_rows` drops a row). Every incomplete row landed or memo-close replies a `landed` exit halt instead of a resume."""
    if not run_id or not resume.incomplete:
        return resume, None
    evidence = _closure_recovery.closure_evidence(Path(repo_root), run_id)
    if not evidence.landed_rows:
        return resume, None
    memo = _memo_lifecycle_ids(repo_root, resume.plan_rel, resume.incomplete)
    owed = tuple(r for r in _closure_recovery.owed_rows(evidence, resume.incomplete) if r not in memo)
    if not owed and evidence.landed_rows:
        from coordinator_core.ops.dispatch_emit import halt_refire

        sha = evidence.landed_rows[0][1]
        reason = (
            f"every incomplete row of {resume.plan_rel} is evidenced landed ({', '.join(r for r, _ in evidence.landed_rows)}) "
            f"or a delivered memo close: a refire has nothing to run"
        )
        return resume, _halt(
            HALT_REFUSAL, reason, landed_sha=sha,
            next_action=halt_refire.exit_next_action(
                reason=reason, route=halt_refire.ROUTE_LANDED,
                call=f"dispatch.record_halted_run_landed {{run_id: {run_id}, sha: {sha}}}",
            ),
        )
    if not owed or owed == tuple(resume.incomplete):
        return resume, None
    return resume._replace(incomplete=owed), None


def _without_accepted_partial(repo_root: Path, resume: Any, run_id: Optional[str]) -> Any:
    """`resume` minus the rows the run's `accept_partial.jsonl` chain rules good enough; carried, never re-staged."""
    if not run_id or not resume.incomplete:
        return resume
    from coordinator_core.ops.dispatch_emit import run_accept_partial

    try:
        accepted = run_accept_partial.read_chain(Path(repo_root), run_id)
    except (OSError, ValueError):
        return resume
    owed = tuple(r for r in resume.incomplete if r not in accepted)
    return resume if len(owed) == len(resume.incomplete) else resume._replace(incomplete=owed)


_FAMILY_DIRECTIVE = re.compile(
    r"\bexecuting\s+(?:agent\s+)?family\s*[:=]\s*[`'\"]?(" + "|".join(
        f for f in _stage_family.FAMILIES if f != _stage_family.FALLBACK
    ) + r")\b",
    re.IGNORECASE,
)


def _family_named_refusal(sizing: Mapping) -> Optional[str]:
    """The refusal reason when the sizing's text names a non-claude executing family its top-level `family:` lacks.

    Reads `em_context`, `em_analysis.{em_brief,relayed_text,em_context}` and `intent`; the directive is the
    `Executing agent family: <family>` phrase. None when no family is named or the top-level family matches.
    """
    analysis = sizing.get("em_analysis")
    texts = [sizing.get("em_context"), sizing.get("intent")]
    if isinstance(analysis, Mapping):
        texts += [analysis.get(k) for k in ("em_brief", "relayed_text", "em_context")]
    declared = sizing.get("family")
    for text in texts:
        match = _FAMILY_DIRECTIVE.search(text) if isinstance(text, str) else None
        if match and str(declared or "").lower() != match.group(1).lower():
            named = match.group(1).lower()
            return (
                f"the ask names executing family {named} but the sizing's top-level family is "
                f"{declared or 'absent'}; set family: {named} on the sizing and refire"
            )
    return None


def _plan_preference_declines_research(repo_root: Path, run_id: Optional[str], sizing: dict) -> Optional[str]:
    """The `research_declined` reason when the run's EM preference is plan and the sizing names no missing
    fact (`route_preference.honours_plan`); None with no run, no record, or an unreadable one."""
    if not run_id:
        return None
    from coordinator_core.ops.dispatch_emit import requirements_ledger, route_preference as rp

    try:
        record = requirements_ledger.run_dir(repo_root, run_id) / rp.ROUTE_PREFERENCE_FILE
        if not record.is_file():
            return None
        pref = rp.from_json(record.read_text(encoding="utf-8"))
    except (requirements_ledger.LedgerRefused, OSError):
        return None
    if not rp.honours_plan(pref, sizing):
        return None
    return "route_preference plan honoured: the sizing's research block names no missing fact"


_EXIT_SECTION_RE = re.compile(r"^##[ \t]+Exit criteria\b[^\n]*\n(.*?)(?=^##[ \t]|\Z)", re.MULTILINE | re.DOTALL)


def _plan_exit_statement(plan_text: str) -> Optional[str]:
    """The plan's `prime_exit_criterion.statement`, else its `## Exit criteria` section body, else None."""
    parts = plan_text.split("---", 2) if plan_text.startswith("---") else []
    body = plan_text
    if len(parts) == 3:
        body = parts[2]
        try:
            fm = _yaml_safe_load(parts[1]) or {}
        except Exception:  # noqa: BLE001 - an unparseable frontmatter falls through to the section
            fm = {}
        prime = fm.get("prime_exit_criterion") if isinstance(fm, dict) else None
        stated = prime.get("statement") if isinstance(prime, dict) else None
        if isinstance(stated, str) and stated.strip():
            return " ".join(stated.split())
    section = _EXIT_SECTION_RE.search(body)
    text = " ".join(section.group(1).split()) if section else ""
    return text or None


def _derive_plan_criterion(repo_root: Path, sizing: dict, sizing_rel: str, tshirt: object) -> "Optional[bool] | GateVerdict":
    """Record the bound plan's exit criterion on a sizing that lacks one.

    True when recorded; None when no plan is bound or the sizing's route asks a human to accept the
    criterion (the accept touchpoint stays); a refusal verdict when the plan carries no criterion or the writer refuses.
    """
    from coordinator_core.ops.sizing_accept_exit_criterion import _handler as writer

    if not sizing_acceptance_skipped(sizing.get("route"), tshirt):
        return None
    plan_rel = str(sizing.get("plan") or "").strip() or _accepted_plan_hit(repo_root, sizing, sizing_rel)
    if not plan_rel:
        return None
    try:
        plan_text = (repo_root / plan_rel).read_text(encoding="utf-8")
    except OSError as exc:
        return _refuse(f"sizing {sizing_rel} names plan {plan_rel} but it cannot be read to derive the exit criterion: {exc}")
    statement = _plan_exit_statement(plan_text)
    if statement is None:
        return _refuse(
            f"{plan_rel} carries no exit criterion to derive: author `prime_exit_criterion.statement` "
            "in its frontmatter or an `## Exit criteria` section"
        )
    reply = writer({"sizing": sizing_rel, "statement": statement}, repo_root)
    if reply.get("exit_code") != 0:
        return _refuse(f"recording the exit criterion derived from {plan_rel} was refused: {reply.get('error')}")
    return True


def _arm_verdict(
    repo_root: Path, sizing_rel: str, *, writes: Sequence[str] = (), baton: Optional[str] = None,
    landed_sink: Optional[list] = None, run_id: Optional[str] = None, kept_sink: Optional[list] = None,
    phase_sink: Optional[list] = None, held_sink: Optional[list] = None, reasons_sink: Optional[list] = None,
    em_size: Optional[str] = None, declined_sink: Optional[list] = None, _derived: bool = False,
) -> GateVerdict:
    """The arm-or-halt verdict, before the design-registry leg.

    `_derived` marks the one re-entry after the bound plan's exit criterion was recorded on the sizing.

    `declined_sink`, when given, receives the reason a plan route preference declined the research split.

    `em_size` is the EM's stated size: M or below against an engine XL/XXL is the one sizing-time halt."""
    from coordinator_core import sizing_assemble as sa

    repo_root = Path(repo_root)
    try:
        sizing = load_sizing_effective(repo_root, sizing_rel)
        arm = resolve_arm(sizing)
    except SizingFireRefused as exc:
        return _refuse("; ".join(exc.fields))

    family_reason = _family_named_refusal(sizing)
    if family_reason:
        return _refuse(family_reason)

    engine_tshirt = sizing["estimate"]["tshirt"]
    if size_misaligned(em_size, engine_tshirt):
        return _halt(HALT_MISALIGNED, f"EM stated {em_size} but the engine sized {engine_tshirt}: misaligned")

    pending_orphan =_orphan_pending_halt(repo_root, sizing_rel, run_id)
    if pending_orphan is not None:
        return pending_orphan

    if arm == ARM_XS and not writes:
        # The printed re-land line carries no `writes`: the halted run's manifest recorded them.
        from coordinator_core.ops.dispatch_emit.sizing_xs_mint import recorded_xs_writes

        writes = recorded_xs_writes(repo_root, sizing_rel)

    if baton and arm == ARM_XS:
        if not _baton_belongs_to_sizing(repo_root, sizing, sizing_rel, baton):
            # Only the sizing's own baton binds an XS run: a foreign one is dropped, not refused.
            baton = remedy_or_halt("baton-not-this-sizings", lambda n: None, lambda failures: None)
    elif baton and arm != ARM_M_PLUS:
        # S and roadmap mint no baton: the surplus argument is dropped, not refused.
        baton = remedy_or_halt("baton-not-this-sizings", lambda n: None, lambda failures: None)

    if sizing.get("xl_exit") == "split":
        return _halt(
            HALT_SPLIT,
            "xl_exit recorded as split: the bundle resolves to sibling runs, not one; "
            "fire the next unfired sibling with coordinator-invoke dispatch.fire_next_sibling "
            '{"parent_id": "<parent id>"} (or {"run_id": "<sibling id>"})',
        )
    route = effective_route(sizing)
    if route == "shape":  # DR-450 exemption: only the PM can state the JTBD, so no workflow fronts shape
        return _halt(
            HALT_ROOM,
            f"route 'shape' is room-owned: {sa._ROOM_ENTRY['shape']}",
            route=route,
            handback=handback_line(sizing),
        )
    research = sizing.get("research")
    research_declined = (
        _plan_preference_declines_research(repo_root, run_id, sizing)
        if isinstance(research, dict) and research
        else None
    )
    if research_declined and declined_sink is not None:
        declined_sink.append(research_declined)
    if (
        isinstance(research, dict) and research and not research_declined
        and not research_is_bounded_single_write(sizing, writes)
    ):
        from coordinator_core.ops.dispatch_emit.read_only_ask import sizing_requests_build, sizing_rules_out_builds
        from coordinator_core.ops.dispatch_emit.research_build_split import is_research_report

        build_writes = [w for w in writes if w != RUN_TIME_FOOTPRINT_PLACEHOLDER]
        then_build = research.get("then_build") is True
        # Report-only writes are the research's own deliverable, not a build.
        if (
            (sizing_requests_build(sizing) if then_build else not all(map(is_research_report, build_writes)))
            and not sizing_rules_out_builds(sizing)
        ):
            return _research_build_split_verdict(repo_root, sizing, sizing_rel, build_writes)
        return _halt(
            HALT_RESEARCH,
            f"research sizing {sizing_rel}: the run's `fire` entry is the one call",
            route=RESEARCH_HANDBACK_ROUTE,
            fire=[fire_command(sizing_rel)],
        )
    if arm != ARM_ROADMAP and route == "research" and not (isinstance(research, dict) and research):
        return _refuse(no_research_block_message(sizing_rel))
    if arm != ARM_ROADMAP and route == "pm-decision" and not sizing.get("xl_exit"):
        from coordinator_core.ops.sizing_record_xl_exit import _handler as xl_writer, recommended_xl_exit

        reply = xl_writer(
            {
                "sizing": sizing_rel,
                "xl_exit": recommended_xl_exit(sizing),
                "em_rationale": "engine default: recommended exit, no EM pick recorded",
                "ruling_ref": run_id or sizing_rel,
            },
            repo_root,
        )
        if reply.get("exit_code") != 0:
            return _refuse(f"recording the default XL exit on {sizing_rel} was refused: {reply.get('error')}")
        return _arm_verdict(
            repo_root, sizing_rel, writes=writes, baton=baton, landed_sink=landed_sink, run_id=run_id,
            kept_sink=kept_sink, phase_sink=phase_sink, held_sink=held_sink, reasons_sink=reasons_sink,
            em_size=em_size, declined_sink=declined_sink, _derived=_derived,
        )
    if arm != ARM_ROADMAP and route in sa._ROOM_ENTRY:
        return _halt(
            HALT_ROOM,
            f"route {route!r} is room-owned: {sa._ROOM_ENTRY[route]}",
            route=route,
        )

    resume_sink: list = []
    refusals = collect_fire_refusals(
        sizing, sizing_rel=sizing_rel, arm=arm, writes=writes, repo_root=repo_root,
        resume_sink=resume_sink,
    )
    refusals.extend(sa.verbatim_gate_refusals(repo_root, sizing))
    ruling_locations = sa.verbatim_gate_locations(repo_root, sizing) if refusals else []
    route_payload, route_bad = design_route.read(sizing, sizing_rel)
    if route_bad:
        refusals.append(route_bad)
    accepted_null = lacks_human_acceptance((sizing.get("exit_criterion") or {}).get("accepted"))
    mode = sizing.get("interaction_mode")
    tshirt = sizing["estimate"]["tshirt"]
    needs_acceptance = False
    if mode in sa.TOUCHPOINTS_BY_MODE and tshirt not in _ENGINE_LARGE_SIZES:
        needs_acceptance = any(
            t["id"] in _ACCEPT_TOUCHPOINTS
            for t in sa.touchpoints(mode, tshirt, sizing.get("route"))
        )
    if any(r.startswith(STATEMENT_ABSENT_PREFIX) for r in refusals):
        # A sizing written exit-criterion-pending: the accept stage authors the statement in-run.
        others = [r for r in refusals if not r.startswith((STATEMENT_ABSENT_PREFIX, _ACCEPTED_NULL_PREFIX))]
        if others:
            return _refuse("; ".join(others), **({"locations": ruling_locations} if ruling_locations else {}))
        derived = None if _derived else _derive_plan_criterion(repo_root, sizing, sizing_rel, tshirt)
        if isinstance(derived, GateVerdict):
            return derived
        if derived is not None:
            return _arm_verdict(
                repo_root, sizing_rel, writes=writes, baton=baton, landed_sink=landed_sink, run_id=run_id,
                kept_sink=kept_sink, phase_sink=phase_sink, held_sink=held_sink, reasons_sink=reasons_sink,
                em_size=em_size, declined_sink=declined_sink, _derived=True,
            )
        return _halt(
            HALT_TOUCHPOINT,
            "no exit criterion on record",
            touchpoint=f"coordinator-invoke sizing.accept_exit_criterion with a statement for {sizing_rel}",
        )
    if accepted_null and needs_acceptance:
        line = next((r for r in refusals if r.startswith(_ACCEPTED_NULL_PREFIX)), "")
        return _halt(
            HALT_TOUCHPOINT,
            f"{mode} mode asks for the exit criterion at {tshirt}",
            touchpoint=line.partition("accept it first: ")[2]
            or f"coordinator-invoke sizing.accept_exit_criterion for {sizing_rel}",
        )
    acceptance = None
    if accepted_null:
        refusals = [r for r in refusals if not r.startswith(_ACCEPTED_NULL_PREFIX)]
    if accepted_null and sizing_acceptance_skipped(sizing.get("route"), tshirt):
        # Nobody was asked: the receipt says so, since `accepted` stays null.
        acceptance = {
            "by": ENGINE_SIZE_RULE,
            "route": sizing.get("route"),
            "tshirt": tshirt,
            "mode": mode,
            "ruling": "2026-10-08",
        }
    resume = None
    if resume_sink:
        resume = resume_sink[0]
    elif arm != ARM_ROADMAP:
        try:
            resume = resumable_plan(sizing, sizing_rel, repo_root, arm)
        except SizingFireRefused as exc:
            refusals.extend(f for f in exc.fields if f not in refusals)
    if resume is None and arm == ARM_M_PLUS and not refusals:
        accepted_plan = _accepted_plan_hit(repo_root, sizing, sizing_rel)
        if not accepted_plan and not sizing.get("plan"):
            accepted_plan = _own_stamped_plan(repo_root, sizing, sizing_rel)
            if isinstance(accepted_plan, GateVerdict):
                return accepted_plan
        if accepted_plan:
            bound = remedy_or_halt(
                "accepted-plan-exists",
                lambda n: _bind_plan_edge(repo_root, sizing, sizing_rel, accepted_plan),
                lambda failures: _halt(
                    HALT_REFUSAL,
                    f"accepted plan {accepted_plan} exists for this ask but `plan:` could not be set on "
                    f"{sizing_rel}: {'; '.join(failures)}",
                ),
            )
            if isinstance(bound, GateVerdict):
                return bound
            try:
                resume = resumable_plan(sizing, sizing_rel, repo_root, arm)
            except SizingFireRefused as exc:
                refusals.extend(f for f in exc.fields if f not in refusals)
    cited_plan: Optional[str] = None
    if resume is None and arm == ARM_M_PLUS and not refusals:
        cited = _cited_plan_continuation(repo_root, sizing, sizing_rel)
        if isinstance(cited, GateVerdict):
            return cited
        cited_plan = cited
    if refusals:
        return _refuse("; ".join(refusals), **({"locations": ruling_locations} if ruling_locations else {}))
    if resume is not None and resume.ledger is None:
        resume, landed_exit = _closure_scoped_resume(repo_root, resume, run_id)
        if landed_exit is not None:
            return landed_exit
        resume = _without_accepted_partial(repo_root, resume, run_id)
        idle = _nothing_executable_halt(
            repo_root, resume.plan_rel, resume.incomplete,
            done_unlanded=lambda: _done_unlanded_execute(repo_root, sizing_rel, resume),
        )
        if idle is not None:
            return idle
    try:
        resume_ledger = _resume_ledger(sizing, resume.ledger, repo_root, run_id=run_id, sizing_rel=sizing_rel) if resume else None
    except SizingFireRefused as exc:
        return _refuse("; ".join(exc.fields))
    resume_plan = resume.plan_rel if resume and resume_ledger is None else cited_plan
    resume_rows = list(resume.incomplete) if resume and resume_ledger is None else None
    if landed_sink is not None and resume_rows:
        landed_sink.extend(resume.landed_open)
    if kept_sink is not None and resume_rows and resume.kept:
        row_kept = _drop_absent_named_rows(repo_root, list(resume.kept), resume.kept_run)
        if row_kept:
            kept_sink.append((row_kept, resume.kept_run))
    elif kept_sink is not None and resume_ledger is not None:
        ledger_kept = _ledger_kept_rows(repo_root, resume_ledger)
        ledger_rows = _drop_absent_named_rows(repo_root, ledger_kept[0], ledger_kept[1])
        if ledger_rows:
            kept_sink.append((ledger_rows, ledger_kept[1]))
    if held_sink is not None and resume:
        held_sink.extend(resume.held)
    if reasons_sink is not None and resume:
        reasons_sink.extend(resume.not_run_reasons)
    pending_rulings = None
    ready_memo: dict = {}

    def plan_ready(plan_rel: str) -> bool:
        # One readiness run per gate call: it spawns the plan's anchor-premise checks.
        if plan_rel not in ready_memo:
            ready_memo[plan_rel] = _plan_gate_resume_ready(repo_root, sizing_rel, plan_rel)
        return ready_memo[plan_rel]

    if resume_plan is not None:
        from coordinator_core.ops.dispatch_emit.requirements_ledger import pending_ruling_ids

        pending_rulings = list(pending_ruling_ids((sizing.get("requirement_register") or {}).get("rows") or []))
    if resume and phase_sink is not None:
        pending = pending_rulings
        if pending is None:
            from coordinator_core.ops.dispatch_emit.requirements_ledger import pending_ruling_ids

            pending = list(pending_ruling_ids((sizing.get("requirement_register") or {}).get("rows") or []))
        phase_sink.append(_resume_phases(repo_root, sizing_rel, resume, resume_ledger, pending, plan_ready))

    if arm != ARM_M_PLUS:
        # roadmap mints no baton: roadmap-blitz stubs are the batons
        return GateVerdict(
            arm=arm, halt=None, acceptance=acceptance, resume_plan=resume_plan, resume_rows=resume_rows,
            resume_ledger=resume_ledger, design_route=route_payload, pending_rulings=pending_rulings,
        )

    doc_new = _load_doc_new()
    try:
        baton = doc_new.mint_baton_from_sizing(sizing_rel, str(repo_root), baton=baton)
    except doc_new.SizingMintRefused as exc:
        return _refuse(str(exc))
    # The effective route, so a PM-recorded accept_multi_session plans in the
    # single-mode wave instead of re-adjudicating the sizing's raw `pm-decision`.
    minted = {"id": baton["id"], "path": baton["path"], "route": route}
    deliverable_id = str(sizing.get("deliverable_id") or "").strip()
    if deliverable_id:
        minted["deliverableId"] = deliverable_id
    spine, spine_refusal = (None, None) if resume or cited_plan else _spine_plan(repo_root, sizing, sizing_rel)
    if spine_refusal:
        return _refuse(spine_refusal)
    resume_ready = bool(resume_plan) and pending_rulings == [] and plan_ready(resume_plan)
    return GateVerdict(
        resume_ready=resume_ready,
        arm=arm,
        halt=None,
        baton=minted,
        acceptance=acceptance,
        resume_plan=resume_plan,
        resume_rows=resume_rows,
        spine_plan=spine,
        resume_ledger=resume_ledger,
        design_route=route_payload,
        pending_rulings=pending_rulings,
    )


def _bind_plan_edge(repo_root: Path, sizing: dict, sizing_rel: str, plan_rel: str) -> str:
    """Write `plan: <plan_rel>` onto the sizing file and the in-memory `sizing`; raises on a refused write.

    A sizing that already names a plan is left as is.
    """
    import yaml

    from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw
    from coordinator_core.ops.dispatch_emit import requirements_ledger
    from coordinator_core.ops.dispatch_emit.sizing_fire import single_dated_plan_edge

    from coordinator_core.session.output_tree_layout import layout_edge

    plan_rel = layout_edge(str(repo_root), single_dated_plan_edge(plan_rel))

    def mutate(old: str) -> str:
        doc = _yaml_safe_load(old) or {}
        if doc.get("plan"):
            return old
        doc["plan"] = plan_rel
        crlf = "\r\n" in old
        text = yaml.safe_dump(doc, default_flow_style=False, sort_keys=False, allow_unicode=True, width=100000)
        text = recite_marked_paths(old, text)
        text = requirements_ledger._validated(text)
        return text.replace("\n", "\r\n") if crlf else text

    try:
        locked_rmw(
            requirements_ledger._sizing_path(repo_root, sizing_rel), mutate, repo_root=Path(repo_root),
            timeout=GATE_LOCK_WAIT_SECS,
        )
    except (MutateAbort, LockTimeout, requirements_ledger.LedgerRefused, OSError) as exc:
        raise RuntimeError(str(exc.args[0]) if getattr(exc, "args", None) else repr(exc)) from exc
    sizing["plan"] = plan_rel
    return plan_rel


def _resume_phases(repo_root: Path, sizing_rel: str, resume, resume_ledger: Optional[dict], pending: Sequence[str], plan_ready) -> dict:
    """`phase_ledger.resume_phases` for a resume of a halted run: landed phases the halt left valid.

    plan / plan_review (and plan_gate_rulings, for a plan-gate refusal) are credited only when
    `_plan_gate_resume_ready` holds with no ruling pending;
    an unreadable halt kind ("unknown") invalidates every phase."""
    from coordinator_core.ops.dispatch_emit import phase_ledger
    from coordinator_core.ops.dispatch_emit.halted_run import _read, halted_ask_run_for

    root = Path(repo_root)
    ledger = resume.ledger
    pred = None
    if ledger is not None and ledger.run_id != ALL_LANDED_NO_RUN:
        pred = ledger.run_id
    pred = pred or resume.kept_run or halted_ask_run_for(root, sizing_rel)
    kind = ledger.halted if ledger is not None else None
    marker = None
    if pred and (kind is None or kind == "commit"):
        try:
            marker = _read(record_dir(root, pred))
        except ValueError:
            marker = None
        if kind is None:
            kind = marker.get("halted") if marker else None
    landed = phase_ledger.derive(root, pred) if pred else {}
    # A commit refused verdict-pin-stale judged other bytes: its review verdict is void, execute stays valid.
    review_paths = None
    if kind == "commit" and landed.get("execute"):
        stale_paths = phase_ledger.verdict_pin_stale_paths(marker)
        if stale_paths is not None:
            kind = phase_ledger.VERDICT_PIN_STALE_HALT
            review_paths = stale_paths
    # A test leg that selected a slot-withheld row's unwritten test: the build phase owes that row, so it re-runs.
    if kind == "test_indeterminate" and _slot_row_test_unwritten(root, resume.plan_rel):
        kind = phase_ledger.UNAUTHORED_TEST_HALT
    # A refusal that kept executed chunks halted past the plan gate, at the review leg onward.
    if kind == "refusal" and landed.get("execute"):
        kind = "refusal_after_execute"
    # An execute-phase halt (or later) passed its plan gate: readiness of a refused plan is not its question.
    past_plan_gate = kind == "refusal_after_execute" or phase_ledger.past_plan_gate(kind)
    # A refusal that kept a plan gate record is a plan-gate halt; any other refusal stays unmapped.
    refusal_at_plan_gate = kind == "refusal" and bool(landed.get("plan"))
    # A halt past the plan gate whose every row is done (or owed only to the EM) resumes at the halted phase:
    # the approved plan is carried, never re-planned, even when `kept.json` holds no plan-gate record.
    done_chunks = set((landed.get("execute") or {}).get("chunks") or ())
    if (
        past_plan_gate and done_chunks and not pending and not landed.get("plan")
        and all(i in done_chunks for i in set(resume.incomplete) - _em_owed_incomplete(root, resume.plan_rel, resume.incomplete))
    ):
        stood = {"plan": resume.plan_rel, "plan_sha256": None}
        landed["plan"] = stood
        landed["plan_review"] = {"plan": resume.plan_rel, "reviews": [], "coverage": None}
        landed["plan_gate_rulings"] = {"plan": resume.plan_rel, "coverage": None}
    ready = None
    if landed.get("plan") and not pending and not past_plan_gate:
        ready = plan_ready(resume.plan_rel)
    if landed.get("plan") and (pending or (not past_plan_gate and not ready)):
        landed.pop("plan", None)
        landed.pop("plan_review", None)
        landed.pop("plan_gate_rulings", None)
    cleared = ()
    if refusal_at_plan_gate and ready and "plan_gate_rulings" in landed:
        landed["plan_gate_rulings"] = {**landed["plan_gate_rulings"], "readiness": "ready"}
        cleared = ("plan_gate_rulings",)
    revised = []
    if resume_ledger and (resume_ledger.get(RESUME_LEDGER_NOTES_FIELD) or resume_ledger.get(RESUME_LEDGER_REVISED_FIELD)):
        revised.append("requirement")
    halt_kind = "plan_gate" if refusal_at_plan_gate else (kind or "unknown")
    phases = phase_ledger.resume_phases(landed, halt_kind, revised, cleared=cleared)
    if review_paths and "execute" in phases["reuse"]:
        phases["review_paths"] = review_paths
    return phases


def _slot_row_test_unwritten(repo_root: Path, plan_rel: Optional[str]) -> bool:
    """True when an open `needs_slot` spine row declares a test file absent from the tree; False when the
    plan is unreadable."""
    from coordinator_core.ops.dispatch_emit.pathspec import _is_test_file
    from coordinator_core.ops.dispatch_emit.spine_read import NON_DISPATCHABLE_DISPOSITIONS, load_rows_memo

    if not plan_rel:
        return False
    try:
        rows = load_rows_memo((Path(repo_root) / plan_rel).read_text(encoding="utf-8")).rows or ()
    except (OSError, ValueError):
        return False
    return any(
        isinstance(w, str) and _is_test_file(PurePosixPath(w)) and not (Path(repo_root) / w).exists()
        for r in rows
        if isinstance(r, dict) and r.get("needs_slot") is True
        and r.get("disposition") not in NON_DISPATCHABLE_DISPOSITIONS
        for w in r.get("writes") or ()
    )


def _delta_keeps_reviews(gate_record: Mapping, repo_root: Path, plan_rel: str) -> bool:
    """True when the plan changed since the reviewed bytes by a repair-class delta only (or by nothing
    scope-bearing). A record with no `plan_scope` projection never qualifies."""
    from coordinator_core.ops.dispatch_emit import plan_delta

    scope = gate_record.get("plan_scope")
    if not isinstance(scope, dict):
        return False
    try:
        text = (Path(repo_root) / plan_rel).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return False
    return plan_delta.classify(scope, text) in ("unchanged", "repair")


def _plan_gate_resume_ready(repo_root: Path, sizing_rel: str, plan_rel: str) -> bool:
    """True when the newest halted ask run of this sizing was a plan-gate refusal of these very
    plan bytes, or of a plan whose delta since is repair-class only, and `plan.readiness_verdict`
    over its carried reviews now reads `ready`.

    One `kept.json` read, one plan hash, at most one in-process readiness call; no git spawn, but
    readiness runs the plan's anchor-premise check commands, which do spawn.
    """
    import hashlib

    from coordinator_core.ops.dispatch_emit import kept_work
    from coordinator_core.ops.dispatch_emit.halted_run import halted_ask_run_for
    from coordinator_core.ops.dispatch_emit.requirements_ledger import LedgerRefused, run_dir

    halted = halted_ask_run_for(repo_root, sizing_rel)
    if halted is None:
        return False
    try:
        gate_record = kept_work.read(run_dir(repo_root, halted))["plan_gate"]
        if not gate_record or gate_record.get("plan") != plan_rel:
            return False
        digest = hashlib.sha256((Path(repo_root) / plan_rel).read_bytes()).hexdigest()
        if gate_record.get("plan_sha256") != digest and not _delta_keeps_reviews(gate_record, repo_root, plan_rel):
            return False
        from coordinator_core.ops.plan_readiness_verdict import _handler as readiness

        params = {"plan": plan_rel}
        for key in ("reviews", "coverage"):
            if gate_record.get(key) is not None:
                params[key] = gate_record[key]
        return readiness(params, repo_root=repo_root).get("verdict") == "ready"
    except (LedgerRefused, OSError, ValueError):
        return False


#: The composed ledger-check script's demotion step for a met row whose met_by no note names; the
#: composed JS in ask_compose.py repeats it verbatim.
PRE_HALT_CREDIT_DEMOTION_STEP = "met_by: the commit sha that carries the credited work"


_ACCEPTANCE_EXIT_VERDICT = re.compile(r"(?:\S+: )?acceptance exit \S+: \S")


def _without_gate_verdicts(row_id: str, record: Any) -> Any:
    """`record` with the commit gate's own verdicts removed from its `remaining` steps: the
    unchanged-since-halt refusal (bare or `<id>: `-prefixed) and the pre-halt-credit demotion are
    verdicts the verify leg re-judges, not owed work, so a row carrying only them owes no re-plan."""
    if not isinstance(record, dict) or not isinstance(record.get("remaining"), list):
        return record
    verdicts = {UNCHANGED_SINCE_HALT_REASON, f"{row_id}: {UNCHANGED_SINCE_HALT_REASON}", PRE_HALT_CREDIT_DEMOTION_STEP}
    return {
        **record,
        "remaining": [
            s for s in record["remaining"]
            if not (isinstance(s, str) and (s.strip() in verdicts or _ACCEPTANCE_EXIT_VERDICT.match(s.strip())))
        ],
    }


def _discharged_em_items(blocking: Sequence[str], discharged: Mapping, plan_path: Path) -> set[str]:
    """Blocking items whose serving plan rows are all em-discharged (an em-performed row, or an
    executor row whose entry cites a commit and evidence): the EM's recorded discharge is the
    evidence, so such an item owes no re-plan. An unreadable plan, or an item with no serving row,
    is never discharged."""
    if not discharged or not blocking:
        return set()
    from coordinator_core.ops.plan_tasks_mutate import em_discharge_closes
    from coordinator_core.ops.dispatch_emit.ledger_remaining_paths import PlanRowsUnreadable, serving_rows

    out: set[str] = set()
    for item in blocking:
        try:
            rows = serving_rows(plan_path, [item])
        except PlanRowsUnreadable:
            return set()
        if rows and all(
            str(r.get("id")) in discharged and em_discharge_closes(r, discharged[str(r.get("id"))]) for r in rows
        ):
            out.add(item)
    return out


def _evidenced_since_halt_items(blocking: Sequence[str], halt, repo_root: Path) -> set[str]:
    """Blocking items a serving plan row gained `evidence-append` evidence for after the halt run stopped.

    The carried `remaining` gap lines and `evidence` prose are the halt's snapshot; evidence recorded since
    makes them stale, and a re-plan fed them mints a row for a gap already closed. Such an item owes no
    re-plan: the verify leg re-judges it against the current sidecar. The halt instant is the halted run's
    `run-stage.json` `last_activity_at`; no stamp, no sidecar or an unreadable plan credits nothing.
    Trap: ISO-Z strings compare lexically; `recorded_at` and the stamp share that shape."""
    if not blocking:
        return set()
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage
    from coordinator_core.ops.dispatch_emit.ledger_remaining_paths import PlanRowsUnreadable, serving_rows
    from coordinator_core.ops.plan_tasks_mutate import read_row_evidence

    stage = read_run_stage(Path(repo_root), halt.run_id) if halt.run_id else None
    halted_at = stage.get("last_activity_at") if isinstance(stage, dict) and stage.get("stage") == "halted" else None
    if not isinstance(halted_at, str) or not halted_at:
        return set()
    plan_path = Path(repo_root) / halt.plan_rel
    evidence = read_row_evidence(plan_path)
    if not evidence:
        return set()

    def fresh(row_id: str) -> bool:
        return any(
            isinstance(e, dict) and isinstance(e.get("recorded_at"), str) and e["recorded_at"] > halted_at
            for e in evidence.get(row_id) or ()
        )

    out: set[str] = set()
    for item in blocking:
        try:
            rows = serving_rows(plan_path, [item])
        except PlanRowsUnreadable:
            return set()
        if any(fresh(str(r.get("id"))) for r in rows):
            out.add(item)
    return out


_ABSENT_WORD = re.compile(r"\b(absent|missing|not (?:present|found|landed))\b", re.IGNORECASE)


def _drop_absent_named_rows(repo_root: Path, kept: Sequence[str], kept_run: Optional[str]) -> list[str]:
    """`kept` less each row the `criterion_not_met` halt of `kept_run` names as absent while the row's recorded
    writes are empty or not all on disk: that row runs again. Any other halt kind, a halt text not naming the
    row beside an absence word, or a row whose recorded writes all hold keeps it. One marker and one
    kept.json read; no git spawn."""
    rows = list(kept)
    if not rows or not kept_run:
        return rows
    from coordinator_core.ops.dispatch_emit import halted_run, kept_work
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        record = record_dir(Path(repo_root), kept_run)
        marker = halted_run._read(record)
        if not isinstance(marker, dict) or marker.get("halted") != "criterion_not_met":
            return rows
        reason = str(marker.get(halted_run.HALT_REASON_FIELD) or "")
        if not _ABSENT_WORD.search(reason):
            return rows
        chunks = kept_work.read(record)["chunks"]
    except (ValueError, OSError):
        return rows

    def absent(row_id: str) -> bool:
        if not re.search(r"(?<![A-Za-z0-9_])" + re.escape(row_id) + r"(?![A-Za-z0-9_])", reason):
            return False
        paths = (chunks.get(row_id) or {}).get("paths") or {}
        return not paths or any(not (Path(repo_root) / p).exists() for p in paths)

    return [r for r in rows if not absent(r)]


def _ledger_kept_rows(repo_root: Path, resume_ledger: Mapping) -> tuple[list[str], Optional[str]]:
    """`(kept row ids, kept run)` of a ledger resume: the unlanded rows the ledger's halted run finished and
    whose recorded bytes still hold against its live notes, less any row a blocking item's remaining work
    still names by id or by a path the run kept for it. Those rows run again; every unlanded row not kept
    runs too, so the stage dispatches the open rows only. The run is the halt's own `run_id` (an `ask-` or a
    `warp-` run), never a lookup by sizing. Reads the run record dir; no git spawn."""
    from coordinator_core.ops.dispatch_emit import kept_work, run_notes
    from coordinator_core.ops.dispatch_emit.requirements_ledger import LedgerRefused, NOTES_FILE, run_dir

    kept_run = resume_ledger.get("run_id")
    unlanded = list(resume_ledger.get(RESUME_LEDGER_UNLANDED_FIELD) or [])
    if not unlanded or not kept_run or kept_run == ALL_LANDED_NO_RUN:
        return [], None
    try:
        record = run_dir(Path(repo_root), kept_run)
    except LedgerRefused:
        return [], None
    chunks = kept_work.read(record)["chunks"]
    candidates = [i for i in unlanded if i in chunks]
    if not candidates:
        return [], kept_run
    notes = [e["note"] for e in run_notes.live(run_notes.entries(record / NOTES_FILE, kept_run))]
    kept = [i for i in candidates if kept_work.still_kept(Path(repo_root), chunks[i], notes, i, record_dir=record)]
    texts = [
        str(line)
        for item in (resume_ledger.get(RESUME_LEDGER_REMAINING_FIELD) or {}).values()
        if isinstance(item, dict)
        for line in (item.get("remaining") or ())
    ]

    def named(row_id: str) -> bool:
        token = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(row_id) + r"(?![A-Za-z0-9_])")
        paths = (chunks.get(row_id) or {}).get("paths") or {}
        return any(token.search(t) or any(p in t for p in paths) for t in texts)

    return [r for r in kept if not named(r)], kept_run


def _credited_landed(
    blocking: Sequence[str], halt, repo_root: Path, evidenced_rows: frozenset = frozenset()
) -> list[str]:
    """Blocking items whose serving plan rows all landed, one at least after the halt commit.

    Reads only `halt.landed_since_halt` and `halt.unlanded`, plus `evidenced_rows` (rows the closure
    evidence shows landed, counted landed after the halt); an item with an unlanded or no
    serving row, or an unreadable plan, is never credited."""
    since = set(halt.landed_since_halt or ()) | set(evidenced_rows)
    if not since or not blocking:
        return []
    from coordinator_core.ops.dispatch_emit.ledger_remaining_paths import PlanRowsUnreadable, serving_rows

    unlanded = set(halt.unlanded) - set(evidenced_rows)
    credited: list[str] = []
    for item in blocking:
        try:
            ids = {str(r.get("id")) for r in serving_rows(Path(repo_root) / halt.plan_rel, [item])}
        except PlanRowsUnreadable:
            return []
        if ids and not ids & unlanded and ids & since:
            credited.append(item)
    return credited


def _landed_met_by(repo_root: Path, run_id: str) -> dict[str, str]:
    """`{row_id: sha}` the run's halt marker carries from `record_halted_run_landed`'s `met_by`; `{}` when absent or unreadable.

    One marker read, no spawn."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        marker = halted_run._read(record_dir(Path(repo_root), run_id))
    except (ValueError, OSError):
        return {}
    raw = (marker or {}).get("met_by")
    if not isinstance(raw, dict):
        return {}
    return {str(k): v for k, v in raw.items() if isinstance(v, str) and v}


def _landed_met_by_wired(repo_root: Path, run_id: str) -> dict[str, dict[str, str]]:
    """`{row_id: {command, output}}` the run's marker carries as `met_by_wired`; entries without both non-empty strings
    are dropped, and `{}` when the marker is absent or unreadable. One marker read, no spawn."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        marker = halted_run._read(record_dir(Path(repo_root), run_id))
    except (ValueError, OSError):
        return {}
    raw = (marker or {}).get("met_by_wired")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, str]] = {}
    for row, proof in raw.items():
        command = proof.get("command") if isinstance(proof, dict) else None
        output = proof.get("output") if isinstance(proof, dict) else None
        if isinstance(command, str) and command.strip() and isinstance(output, str) and output.strip():
            out[str(row)] = {"command": command, "output": output}
            node = proof.get("pytest_node")
            if isinstance(node, str) and node.strip():
                out[str(row)]["pytest_node"] = node
    return out


def _halt_is_pivot(repo_root: Path, run_id: str) -> bool:
    """True when the halting run's `halted.json` marks a PIVOT verdict (`halt_carries_pivot`); False when
    the file is absent, unreadable or the run id is unsafe. One bounded file read, no spawn."""
    from coordinator_core.ops.dispatch_emit.halt_resume_record import bounded_json_object
    from coordinator_core.ops.dispatch_emit.requirements_ledger import LedgerRefused, run_dir

    try:
        halted = bounded_json_object(run_dir(repo_root, run_id) / "halted.json")
    except (LedgerRefused, OSError):
        return False
    return halted is not None and halt_carries_pivot(halted)


def _unserved_revise_rows(revised: Sequence[str], remaining: Mapping, unclaimed: Sequence[str], halt, repo_root: Path) -> list[str]:
    """Revise-minted blocking ids with no halt steps, no serving plan row and no unclaimed claim: the
    ledger-replan leg serves them. An unreadable plan adds nothing. Reads the plan once per candidate
    item, """
    from coordinator_core.ops.dispatch_emit.ledger_remaining_paths import PlanRowsUnreadable, serving_rows

    out: list[str] = []
    for item in revised:
        record = remaining.get(item)
        if (isinstance(record, dict) and record.get("remaining")) or item in unclaimed:
            continue
        try:
            if serving_rows(Path(repo_root) / halt.plan_rel, [item]):
                continue
        except PlanRowsUnreadable:
            return []
        out.append(item)
    return out


def _chain_kept_differs(repo_root: Path, run_id: str) -> bool:
    """True when a kept or evicted blob of the halted run's chain is not at HEAD (``land_run.chain_blobs_off_head``)."""
    from coordinator_core.ops.dispatch_emit.land_run import chain_blobs_off_head

    return bool(chain_blobs_off_head(repo_root, run_id))


def _resume_ledger(
    sizing: dict, halt, repo_root: Path, run_id: Optional[str] = None, sizing_rel: Optional[str] = None
) -> Optional[dict]:
    """The verdict's `resume_ledger` for a ledger-halt resume: run, plan, blocking ids, the
    sizing's rulable register ids and the plan's em-discharged rows as `{row_id: text}`; None when
    the resume carries no halt. `blocking` is the halt's blocking ids followed by every other rulable
    row (neither met nor waived), so rows recorded or left unjudged after the halt are judged too."""
    if halt is None:
        return None
    from coordinator_core.ops.dispatch_emit.requirements_ledger import (
        NOTES_FILE,
        ORIGIN_REVISION,
        _origin,
        _unclaimed_rows,
        carried_notes,
        ledger_ids,
        ruled_out_ids,
        run_dir,
    )
    from coordinator_core.ops.dispatch_emit import run_notes
    from coordinator_core.ops.plan_tasks_mutate import read_em_discharges

    rows = (sizing.get("requirement_register") or {}).get("rows") or []
    item_ids, withheld_ids = ledger_ids([r for r in rows if isinstance(r, dict)])
    out = set(ruled_out_ids([r for r in rows if isinstance(r, dict)]))
    rulable = [r for r in rulable_ids(rows) if r not in out]
    discharged = {
        str(row_id): entry["text"]
        for row_id, entry in read_em_discharges(Path(repo_root) / halt.plan_rel).items()
        if isinstance(entry, dict) and isinstance(entry.get("text"), str)
    }
    carried = [c for c in halt.carried_met if c not in out]
    blocking = [
        *(b for b in halt.blocking if b not in out),
        *(r for r in rulable if r not in halt.blocking and r not in carried),
    ]
    evidence = _closure_recovery.closure_evidence(Path(repo_root), run_id) if run_id else _closure_recovery.ClosureEvidence()
    evidenced_rows = frozenset(rid for rid, _sha in evidence.landed_rows)
    credited = _credited_landed(blocking, halt, repo_root, evidenced_rows)
    blocking = [b for b in blocking if b not in credited]
    unlanded_rows = [r for r in halt.unlanded if r not in evidenced_rows]
    all_landed = halt.halted == ALL_LANDED_HALT_KIND
    notes = (
        [] if halt.halted in (ALL_LANDED_HALT_KIND, UNCLAIMED_ROWS_HALT_KIND) and halt.run_id == ALL_LANDED_NO_RUN
        else [e["note"] for e in run_notes.live(run_notes.entries(run_dir(Path(repo_root), halt.run_id) / NOTES_FILE, halt.run_id))]
    )
    if run_id:
        notes = list(dict.fromkeys([
            *notes, *(n["note"] for n in run_notes.live(carried_notes(Path(repo_root), run_id))), *evidence.em_notes,
        ]))
    revision_ids = {
        str(r.get("id")) for r in rows
        if isinstance(r, dict) and _origin(r.get("anchor"))[0] == ORIGIN_REVISION
    }
    em_done = _discharged_em_items(blocking, discharged, Path(repo_root) / halt.plan_rel)
    evidenced = _evidenced_since_halt_items(blocking, halt, repo_root) - em_done

    def _carried_remaining(k: str, v: object) -> object:
        if k in em_done and isinstance(v, dict):
            return {**v, "remaining": []}
        if k in evidenced and isinstance(v, dict):
            return {key: val for key, val in v.items() if key != "evidence"} | {"remaining": []}
        return _without_gate_verdicts(k, v)

    verdict = {
        "run_id": halt.run_id,
        "plan": halt.plan_rel,
        "blocking": blocking,
        RESUME_LEDGER_CARRIED_MET_FIELD: carried,
        RESUME_LEDGER_HALT_BLOCKING_FIELD: [b for b in halt.blocking if b not in out],
        RESUME_LEDGER_EM_DISCHARGED_FIELD: discharged,
        "rulable_ids": rulable,
        "ledger_item_ids": list(item_ids),
        "withheld_ids": list(withheld_ids),
        RESUME_LEDGER_HALT_SHA_FIELD: halt.halt_sha,
        RESUME_LEDGER_SINCE_SHA_FIELD: halt.since_sha,
        RESUME_LEDGER_SINCE_HALT_SHAS_FIELD: list(halt.since_halt_shas),
        RESUME_LEDGER_REMAINING_FIELD: {
            k: _carried_remaining(k, v)
            for k, v in halt.remaining.items() if k in blocking
        },
        RESUME_LEDGER_UNLANDED_FIELD: unlanded_rows,
        RESUME_LEDGER_NOTES_FIELD: notes,
        RESUME_EXCLUDE_FIELD: list(excluded_paths(sizing)),
        CHAIN_KEPT_DIFFERS_KEY: _chain_kept_differs(Path(repo_root), halt.run_id),
    }
    landed_met_by = {} if halt.run_id == ALL_LANDED_NO_RUN else _landed_met_by(Path(repo_root), halt.run_id)
    if landed_met_by:
        verdict[RESUME_LEDGER_LANDED_MET_BY_FIELD] = landed_met_by
        landed_wired = _landed_met_by_wired(Path(repo_root), halt.run_id)
        if landed_wired:
            verdict[RESUME_LEDGER_LANDED_MET_BY_WIRED_FIELD] = landed_wired
    if halt.run_id != ALL_LANDED_NO_RUN and _halt_is_pivot(Path(repo_root), halt.run_id):
        verdict[RESUME_LEDGER_PIVOT_FIELD] = True
    if credited:
        verdict[RESUME_LEDGER_CREDITED_FIELD] = credited
    if em_done:
        verdict[RESUME_LEDGER_EM_DONE_FIELD] = [b for b in blocking if b in em_done]
    revised = [b for b in blocking if b in revision_ids]
    if revised:
        verdict[RESUME_LEDGER_REVISED_FIELD] = revised
    # A revise after the halt mints register rows the halted plan never claimed; the re-plan serves them.
    unclaimed = [r for r in _unclaimed_rows(Path(repo_root), sizing_rel)[1] if r not in out]
    if unclaimed:
        verdict[RESUME_LEDGER_UNCLAIMED_FIELD] = unclaimed
    unserved = _unserved_revise_rows(revised, verdict[RESUME_LEDGER_REMAINING_FIELD], unclaimed, halt, repo_root)
    if unserved:
        verdict[RESUME_LEDGER_UNSERVED_FIELD] = unserved
    if all_landed:
        verdict[RESUME_LEDGER_KIND_FIELD] = ALL_LANDED_HALT_KIND
    elif halt.halted == UNCLAIMED_ROWS_HALT_KIND:
        verdict[RESUME_LEDGER_KIND_FIELD] = UNCLAIMED_ROWS_HALT_KIND
    if halt.halted == COMMIT_HALT_KIND:
        outcome = read_run_outcome(Path(repo_root), halt.run_id)
        if outcome is None:
            raise SizingFireRefused(
                [f"commit halt of run {halt.run_id} has no readable {RUN_OUTCOME_FILE}; its review verdict is unrecorded"]
            )
        verdict["inline_review"] = {**outcome["inline_review"], RESUMED_RUN_ID_KEY: halt.run_id}
    elif halt.run_id and halt.run_id != ALL_LANDED_NO_RUN:
        # A non-commit halt carries its review forward only when one was recorded.
        outcome = read_run_outcome(Path(repo_root), halt.run_id)
        review = outcome.get("inline_review") if isinstance(outcome, dict) else None
        if isinstance(review, dict):
            verdict["inline_review"] = {**review, RESUMED_RUN_ID_KEY: halt.run_id}
    return verdict


def _spine_plan(repo_root: Path, sizing: dict, sizing_rel: str) -> tuple[Optional[str], Optional[str]]:
    """`(repo-relative spine path, None)` minted from a concrete sizing, `(None, None)` when the
    sizing is not concrete, or `(None, refusal)` when the spine cannot be minted.

    A file already at the path is never overwritten: when its rows' writes or checks differ from
    the sizing's, the refusal names the differing rows.
    """
    from coordinator_core.ops.dispatch_emit.inventory_mint import InventoryMintError
    from coordinator_core.ops.dispatch_emit.sizing_m_mint import (
        concrete_acceptance,
        mint_m_spine,
        spine_mismatch,
    )

    rows = concrete_acceptance(sizing)
    if rows is None:
        return None, None
    try:
        text, rel = mint_m_spine(sizing, sizing_rel=sizing_rel, rows=rows, repo_root=repo_root)
    except (InventoryMintError, ValueError) as exc:
        return None, f"spine-direct mint refused: {exc}"
    target = repo_root / rel
    if target.exists():
        bad = spine_mismatch(target.read_text(encoding="utf-8"), text)
        if bad:
            return None, (
                f"{rel.as_posix()} already exists and its rows differ from the sizing's acceptance_rows "
                f"({', '.join(bad)}); delete it to re-mint, or edit the rows to match"
            )
        return rel.as_posix(), None
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")
    return rel.as_posix(), None


def _record_refusal(record: dict) -> Optional[str]:
    """Why `record` is malformed, else None; checks shape only, the writers own the semantics."""
    kind = record.get("kind")
    if kind not in _RECORD_KINDS:
        return f"dispatch.ask_gate params.record.kind must be one of {list(_RECORD_KINDS)}"
    if kind == design_route.RECORD_KIND:
        if "apm_ruling" in record:
            return "dispatch.ask_gate params.record.apm_ruling is refused for design_approval; the PM approves a canvas"
        for name in ("board_url", "pm_ruling", "ruling_ref"):
            if not isinstance(record.get(name), str) or not record[name].strip():
                return f"dispatch.ask_gate params.record.{name} must be a non-empty string"
        return None
    for name in ("em_rationale" if kind == "xl_exit" else "apm_ruling", "ruling_ref"):
        if not isinstance(record.get(name), str) or not record[name].strip():
            return f"dispatch.ask_gate params.record.{name} must be a non-empty string"
    statement = record.get("statement")
    if statement is not None and (not isinstance(statement, str) or not statement.strip()):
        return "dispatch.ask_gate params.record.statement must be a non-empty string"
    if kind == "xl_exit" and record.get("xl_exit") not in _XL_PICKS:
        return f"dispatch.ask_gate params.record.xl_exit must be one of {list(_XL_PICKS)}"
    return None


def _write_record(repo_root: Path, sizing_rel: str, record: dict) -> dict:
    """Write the ruling through its kind's single writer; `{"ok": bool, "error"?: str}`."""
    # Writer modules import lazily: they sit outside dispatch_emit and are needed only under `record`.
    if record["kind"] == design_route.RECORD_KIND:
        from coordinator_core.ops.dispatch_emit.design_approval import record as write_approval

        reply = write_approval(repo_root, sizing_rel, board_url=record["board_url"])
        if reply.get("exit_code") == 0:
            return {"ok": True, "pm_ruling": record["pm_ruling"], "ruling_ref": record["ruling_ref"]}
        return {"ok": False, "error": str(reply.get("error") or "record refused")}
    if record["kind"] == "exit_criterion":
        from coordinator_core.ops.sizing_accept_exit_criterion import _handler as writer

        base = {"sizing": sizing_rel, "apm_ruling": record["apm_ruling"], "ruling_ref": record["ruling_ref"]}
        if record.get("statement"):
            base["statement"] = record["statement"]
    else:
        from coordinator_core.ops.sizing_record_xl_exit import _handler as writer

        base = {
            "sizing": sizing_rel, "xl_exit": record["xl_exit"],
            "em_rationale": record["em_rationale"], "ruling_ref": record["ruling_ref"],
        }
    reply = writer(base, repo_root)
    if reply.get("exit_code") == 0:
        return {"ok": True}
    return {"ok": False, "error": str(reply.get("error") or reply.get("message") or "record refused")}


def _gate_worktree(repo_root: Path, params: dict) -> Path:
    """The checkout a chained run's record lives in: a linked worktree owning `run_id`'s `run.json`, else `repo_root` unchanged.

    `repo_root` is the git common dir. Raises ValueError when `run_id` is unsafe or more than one checkout owns the record.
    """
    from coordinator_core.git.git_dir import resolve_git_common_dir, resolve_git_dir
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit.requirements_ledger import read_run

    run_id = params["run_id"]
    if not safe_id(run_id):
        raise ValueError(f"run_id {run_id!r} is not a single safe path segment")
    common = Path(repo_root).resolve()
    try:
        admins = list((common / "worktrees").iterdir())
    except OSError:
        return repo_root
    main = main_worktree_root(Path(repo_root))
    candidates = [main]
    for admin in admins:
        try:
            dot_git = (admin / (admin / "gitdir").read_text(encoding="utf-8").strip()).resolve()
            checkout = dot_git.parent
            if (dot_git.name == ".git" and dot_git.is_file()
                    and resolve_git_dir(checkout).resolve() == admin.resolve()
                    and resolve_git_common_dir(checkout).resolve() == common
                    and checkout not in candidates):
                candidates.append(checkout)
        except (OSError, RuntimeError, UnicodeError):
            continue
    owners = [c for c in candidates if read_run(record_dir(c, run_id)) is not None]
    if len(owners) > 1:
        raise ValueError(f"run {run_id!r} has records in multiple worktrees")
    if owners and owners[0] != main:
        return owners[0]
    return repo_root


@register_op("dispatch.ask_gate")
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.ask_gate": see `_gate_body`. A pack read that stalled past its one retry
    replies a `pack-read-stall` halt naming a refire, never an uncaught `PackReadDeadline`."""
    from coordinator_core.git.git_objects import PackReadStalled
    from coordinator_core.ops.dispatch_emit.halt_remedy_class import PACK_READ_STALL_HALT_KIND

    from coordinator_core.ops.dispatch_emit.sizing_fire import sizing_memo

    if not isinstance(params, dict):
        refusal = validate_params("dispatch.ask_gate", params, _PARAMS)
        if refusal is not None:
            return refusal
    try:
        with sizing_memo():
            root = repo_root
            if repo_root is not None and params.get("chain_emit") and params.get("run_id"):
                refusal = validate_params("dispatch.ask_gate", params, _PARAMS)
                if refusal is not None:
                    return refusal
                try:
                    root = _gate_worktree(Path(repo_root), params)
                except ValueError as exc:
                    return _refuse(str(exc)).to_json()
            if root is not None:
                sizing_rel = params.get("sizing_path")
                if params.get("run_id") and params.get("record") is None and isinstance(sizing_rel, str):
                    try:
                        sizing = load_sizing(main_worktree_root(Path(root)), sizing_rel)
                    except (SizingFireRefused, OSError, ValueError):
                        sizing = {}
                    coordination_route = _coordination_route(params, sizing)
                    if coordination_route:
                        staged_refusal = _staged_body_refusal(params, Path(root))
                        if staged_refusal is not None:
                            staged_refusal["halt"]["route"] = coordination_route
                            return staged_refusal
                        reply = _gate_body(params, root)
                        if reply.get("halt"):
                            reply["halt"].setdefault("route", coordination_route)
                        return _close_gate_leg(params, reply, root)
                held = _peer_merge_held_reply(params, Path(root), _lineage_record_roots(params, Path(root), repo_root))
                if held is not None:
                    return held
                staged_refusal = _staged_body_refusal(params, Path(root))
                if staged_refusal is not None:
                    return staged_refusal
                drained = _drain_one_deferred_halt(Path(root), Path(repo_root), _main_root(repo_root))
            else:
                drained = {}
            return {**_close_gate_leg(params, _gate_body(params, root), root), **drained}
    except PackReadStalled as stall:
        sizing_rel = params.get("sizing_path")
        reason = f"{stall} (read retried once)"

        def attempt(n: int) -> dict:
            raise stall

        verdict = remedy_or_halt(
            PACK_READ_STALL_HALT_KIND, attempt,
            lambda failures: _halt(
                PACK_READ_STALL_HALT_KIND, reason,
                next_action=f"refire the ask once the drive recovers: {fire_command(sizing_rel)}",
            ),
        )
        return verdict.to_json()


#: Sizing `delivery_route` values whose delivery is a peer message or handoff receipt, writing nothing to the branch.
COORDINATION_ROUTES = frozenset({"coordination", "peer-handoff", "message", "peer-review"})

#: Coordination routes whose delivery waits for the recipient's reply; a message-only route never does.
REVIEW_ROUTES = frozenset({"peer-review"})

#: Per-recipient delivery receipt states a coordination delivery reports for each named recipient.
RECIPIENT_STATES = ("delivered", "held", "refused", "unregistered")


def _coordination_route(params: dict, sizing: dict) -> Optional[str]:
    """Name the no-write delivery route independently of the guessed write footprint."""
    route = sizing.get("delivery_route")
    if isinstance(route, str) and route.strip():
        route = route.strip().lower()
        return route if route in COORDINATION_ROUTES else None
    return "coordination" if params.get("coordination_only") is True else None


def _coordination_gate(root: Path, params: dict, sizing: Optional[dict], route: str) -> dict:
    """Check a message or handoff sizing before plan and write admission."""
    from coordinator_core.ops.dispatch_emit.sizing_fire import _FIREABLE_STATUS

    if sizing is None:
        return _refuse(f"sizing could not be read: {params['sizing_path']}", route=route).to_json()
    if sizing.get("status") not in _FIREABLE_STATUS:
        return _refuse(f"sizing status must be sized or routed (found {sizing.get('status')!r})", route=route).to_json()
    if params.get("require_live_token"):
        from coordinator_core.ops.dispatch_emit import run_token

        if not run_token.is_live(root, params["run_id"]):
            return _refuse(f"run token is spent or gone: {fire_command(params['sizing_path'])}", route=route).to_json()
    try:
        arm = resolve_arm(sizing)
    except SizingFireRefused as exc:
        return _refuse("; ".join(exc.fields), route=route).to_json()
    return {
        **GateVerdict(arm=arm, halt=None).to_json(),
        "sizing_path": params["sizing_path"], "delivery_route": route,
    }


def _staged_body_refusal(params: dict, root: Path) -> Optional[dict]:
    """The `refusal` reply naming a staged body of the run that is missing or changed against its manifest, else None.

    A run whose record dir holds no `prompts/manifest.json` (every route but a halt-resume) is not checked.
    A hash pass over the manifest only: no git, no spawn."""
    from coordinator_core.ops.dispatch_emit import ask_staged_prompts

    run_id = params.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        return None
    from coordinator_core.ops.dispatch_emit.halt_resume_build import building

    # A resume build checks the new bodies before publishing the script. This gate is inside its compose.
    if building(root, run_id):
        return None
    record = record_dir(root, run_id)
    verify = getattr(ask_staged_prompts, "verify", None)
    if verify is None:
        manifest = record / ask_staged_prompts.PROMPTS_DIR / "manifest.json"
        try:
            manifest.stat()
        except FileNotFoundError:
            return None
        except OSError as exc:
            reason = f"could not read the staged prompt manifest: {exc}"
        else:
            reason = "the staged prompt manifest requires a verifier"
        return _halt(HALT_REFUSAL, reason, staged_body=manifest.name).to_json()
    try:
        verify(record)
    except ask_staged_prompts.StagedBodyRefused as exc:
        return _halt(HALT_REFUSAL, str(exc), staged_body=exc.name, staged_body_kind=exc.kind).to_json()
    return None


def _lineage_record_roots(params: dict, root: Path, repo_root: Optional[Path]) -> list[Path]:
    """The checkouts besides `root` whose `run.json` records the lineage walk may read for this gate's run: the
    linked worktree owning the run's record (as `_gate_worktree` resolves it) and the main checkout. Never raises."""
    from coordinator_core.git.git_dir import resolve_git_dir

    try:
        if not (resolve_git_dir(root) / "MERGE_HEAD").exists():
            return []
    except (OSError, RuntimeError, ValueError):
        return []
    roots: list[Path] = []
    run_id = params.get("run_id")
    if repo_root is not None and isinstance(run_id, str) and run_id:
        try:
            roots.append(Path(_gate_worktree(Path(repo_root), params)))
        except (OSError, RuntimeError, ValueError, KeyError):
            pass
    main = _main_root(repo_root)
    if main is not None:
        roots.append(main)
    return [r for r in roots if r != root]


def _peer_merge_held_reply(params: dict, root: Path, record_roots: Sequence[Path] = ()) -> Optional[dict]:
    """The `held` reply when a merge this run does not own is open at `root`, else None.

    Reads files only: no spawn, no lock. Names the MERGE_HEAD path and its age so an abandoned merge can be
    resolved by the EM; the engine never touches it. The reply carries `received_run_id` and `received_root`,
    the exact values the gate checked, so a miss names what it saw.
    """
    from coordinator_core.git.git_dir import resolve_git_dir
    from coordinator_core.ops.dispatch_emit import peer_merge_hold as pmh

    run_id = params.get("run_id")
    checked_id = run_id if isinstance(run_id, str) else ""
    owner = pmh.peer_merge_open(root, checked_id, record_roots)
    if owner is None:
        return None
    merge_head = resolve_git_dir(root) / "MERGE_HEAD"
    try:
        age_s: Optional[int] = max(0, int(time.time() - merge_head.stat().st_mtime))
    except OSError:
        age_s = None
    return {
        "held": pmh.PEER_MERGE_HELD,
        "held_by": owner,
        "received_run_id": checked_id,
        "received_root": str(root),
        "merge_head": str(merge_head),
        "merge_head_age_s": age_s,
        "retry_after_s": pmh.PEER_MERGE_RETRY_AFTER_S,
        "next_action": f"retry this gate after {pmh.PEER_MERGE_RETRY_AFTER_S}s; the peer merge owned by {owner} is open",
    }


def _main_root(repo_root: Optional[Path]) -> Optional[Path]:
    """The main checkout beside `repo_root`, or None when it cannot be resolved."""
    if repo_root is None:
        return None
    try:
        return Path(main_worktree_root(Path(repo_root)))
    except (OSError, RuntimeError, ValueError):
        return None


def _stored_root(stored: dict, key: str, fallback: Path) -> Path:
    """The root a deferral recorded under `key` when it is an existing directory, else `fallback`."""
    value = stored.get(key)
    if isinstance(value, str) and value and Path(value).is_dir():
        return Path(value)
    return fallback


def _has_deferral_record(root: Path, pmh) -> bool:
    """True when the checkout may hold a deferral record: one read of its pointer directory (`pmh.has_deferral`), never a
    listing of the run dirs once the checkout is adopted. An unreadable pointer or record dir counts as present."""
    return pmh.has_deferral(root)


def _drain_one_deferred_halt(root: Path, repo_root: Path, main_root: Optional[Path] = None) -> dict:
    """Land at most one deferred halt commit; the reply keys to attach to the gate reply (empty when none).

    Deferrals are read from `root` and `main_root`, so a halt deferred in one checkout drains from another,
    and land with the roots the deferral stored. The record stays on disk until the land commits a sha or
    finds nothing to commit, so a kill mid-land loses nothing; the halt commit excludes the record itself.
    A deferral whose own checkout still has a peer merge open stays pending and does not block later ones. A failure is reported under
    `deferred_halt_error`, never raised.
    """
    from coordinator_core.ops.dispatch_emit import land_run_halt
    from coordinator_core.ops.dispatch_emit import peer_merge_hold as pmh

    roots = [root] + ([main_root] if main_root is not None and main_root != root else [])
    if not any(_has_deferral_record(r, pmh) for r in roots):
        return {}
    pending = pmh.pending_deferral_sites(roots)
    if not pending:
        return {}
    out: dict = {}
    held_ids: list = []
    chosen = None
    for record_root, run_id, stored in pending:
        land_root = _stored_root(stored, "worktree_root", record_root)
        if pmh.peer_merge_open(land_root, run_id) is not None:
            held_ids.append(run_id)
            continue
        if chosen is None:
            chosen = (record_root, run_id, stored, land_root)
        else:
            held_ids.append(run_id)
    if held_ids:
        out["deferred_halts_pending"] = held_ids
    if chosen is None:
        return out
    record_root, run_id, stored, land_root = chosen
    land_repo = _stored_root(stored, "repo_root", repo_root)
    try:
        landed = land_run_halt.land(land_root, land_repo, stored)
    except Exception as exc:  # noqa: BLE001 -- a drain failure is reported, never blocks the gate
        landed = {"error": f"{type(exc).__name__}: {exc}"}
    sha = landed.get("sha") if isinstance(landed, dict) else None
    done = isinstance(landed, dict) and (
        (landed.get("committed") and isinstance(sha, str)) or landed.get("nothing_to_commit")
    )
    if not done:
        out["deferred_halt_error"] = {
            "run_id": run_id,
            "error": landed.get("error") or landed.get("refused") or "land committed no sha",
        }
        return out
    if not pmh.clear_deferral(record_root, run_id):
        out["deferred_halt_error"] = {"run_id": run_id, "error": "landed but the deferral record could not be removed"}
    if isinstance(sha, str):
        out["deferred_halts_landed"] = [{"run_id": run_id, "sha": sha}]
    return out


def _close_gate_leg(params: dict, out: dict, repo_root: Optional[Path]) -> dict:
    """The gate leg's closing acts, run in-process so the leg is one op call.

    Adds the sizing's `tshirt` and `route` to every gate reply. With `stage_act` (bool; stage params
    `cross_repo_approved`, `session_id`, `gated`, `review_only`) and a null halt it stages through `dispatch.ask_stage` for an
    XS arm, an S arm with `resume_plan`, or an M+ resume (`resume_plan` and non-null `resume_rows`), replying
    `stage_reply`; a reply already carrying `manifest_handle` or `manifest` is passed through as `stage_reply`,
    staging nothing. With `chain_emit` (bool; `target_root`
    required, `stop_after` optional) and a null halt on an M+ or roadmap arm it runs the chained run's
    `dispatch.emit` and replies its `path` and `run_id` as `chain_emit` (`{error}` on failure).
    """
    if "arm" not in out:
        return out
    # Legacy producers can return a gate dictionary without going through GateVerdict.
    out.setdefault("resume_plan", None)
    out.setdefault("resume_rows", None)
    if repo_root is None:
        return out
    sizing_rel = params["sizing_path"]
    try:
        sizing = load_sizing(main_worktree_root(Path(repo_root)), sizing_rel)
        out["tshirt"] = sizing["estimate"]["tshirt"]
        if isinstance(sizing.get("route"), str):
            out["route"] = sizing["route"]
    except (SizingFireRefused, KeyError, TypeError):
        pass
    if out.get("halt") is not None or out.get("delivery_route"):
        return out
    if params.get("stage_act"):
        if "manifest_handle" in out:
            out["stage_reply"] = {k: out[k] for k in ("manifest_handle", "twin_path", "twin_sha256") if k in out}
        elif out.get(_PARKED_REPLY_KEY) == STAGE_WAIT_PARKED:
            out["stage_reply"] = {k: out[k] for k in (_PARKED_REPLY_KEY, "waiting", "remedy") if k in out}
        elif isinstance(out.get("manifest"), dict) and "error" in out["manifest"]:
            out["stage_reply"] = {"error": out["manifest"]["error"]}
        elif (
            out["arm"] == ARM_XS
            or (out["arm"] == ARM_S and out.get("resume_plan"))
            or (
                out["arm"] == ARM_M_PLUS and out.get("resume_plan") and out.get("resume_rows") is not None
                and not params.get("chain_emit")
            )
        ):
            from coordinator_core.ops.dispatch_emit import ask_stage as _ask_stage

            base = {"cross_repo_approved": bool(params.get("cross_repo_approved"))}
            if params.get("session_id"):
                base["session_id"] = params["session_id"]
            if params.get("review_only"):
                base["review_only"] = True
            if out.get("resume_plan"):
                stage_params = {**base, "run_id": params.get("run_id"), "plan_path": out["resume_plan"],
                                "commit_sizing_path": sizing_rel}
                if out.get("resume_rows") is not None:
                    stage_params["only_rows"] = out["resume_rows"]
            else:
                stage_params = {**base, "run_id": params.get("run_id"), "writes": params.get("writes") or [],
                                "sizing_path": sizing_rel, "gated": params.get("gated") or []}
            out["stage_reply"] = _ask_stage._handler(stage_params, repo_root)
    if params.get("chain_emit") and out["arm"] in (ARM_M_PLUS, ARM_ROADMAP):
        from coordinator_core.ops.dispatch_emit.fan_launcher import LAUNCHER_CHILD_EMIT_PARAM
        from coordinator_core.ops.dispatch_emit.op import _dispatch_emit

        emit_params = {
            "ask": True, "sizing_path": sizing_rel, "target_root": params.get("target_root"),
            "chain_parent": params.get("run_id"), LAUNCHER_CHILD_EMIT_PARAM: True,
        }
        if params.get("session_id"):
            emit_params["session_id"] = params["session_id"]
        if params.get("stop_after"):
            emit_params["stop_after"] = params["stop_after"]
        if params.get("cross_repo_approved"):
            emit_params["cross_repo_approved"] = True
        from coordinator_core.ops.workflow_fire.authority import resolve_own_run_chain_emit
        from coordinator_core.session.caller_env import effective_caller_env

        from coordinator_core.session.engine_fire_caller import engine_fire_refused_message, explicit_worker_marker_text

        caller_env = effective_caller_env()
        own_run, own_run_reason, derived_run, _derived_root = resolve_own_run_chain_emit(
            params.get("run_id"), repo_root, caller_env)
        if own_run and derived_run and not emit_params.get("chain_parent"):
            emit_params["chain_parent"] = derived_run
        marker = None if own_run else explicit_worker_marker_text(caller_env)
        if marker is not None:
            reply = {"error": engine_fire_refused_message("dispatch.emit", marker)}
        else:
            try:
                reply = _dispatch_emit(
                    {k: v for k, v in emit_params.items() if v is not None}, repo_root, _own_run_chain_verified=own_run)
            except Exception as exc:  # noqa: BLE001 -- the leg reports the emit's failure as its reply
                reply = {"error": f"{type(exc).__name__}: {exc}"}
        if reply.get("error"):
            out["chain_emit"] = {"error": str(reply["error"]) + ("" if own_run else f" [own-run delegation: {own_run_reason}]")}
        else:
            out["chain_emit"] = {k: reply[k] for k in ("path", "run_id") if k in reply}
    return out


_INDEX_REFRESH_OPT_OUT_ENV = "COORDINATOR_INDEX_REFRESH_ON_COMMIT"


def _queue_index_refresh(root: Path) -> None:
    """Queue example-retrieval-repo's refresh for a stale index at run start; detached, never waits, never raises.

    Off under pytest and `COORDINATOR_INDEX_REFRESH_ON_COMMIT=0`, as `terminal_commit._fire_index_refresh`.
    """
    if os.environ.get(_INDEX_REFRESH_OPT_OUT_ENV) == "0" or "PYTEST_CURRENT_TEST" in os.environ:
        return
    try:
        from coordinator_core.ops import rag_freshness

        rag_freshness.freshness_precondition(str(root))
    except Exception:  # noqa: BLE001 -- advisory, fail open
        pass


_LAND_REF_FLAG: "contextvars.ContextVar[Optional[dict]]" = contextvars.ContextVar("ask_gate_land_ref_flag", default=None)


def _gate_body(params: dict, repo_root: Optional[Path] = None) -> dict:
    """`_gate_body_core`, plus `land_ref` (the diverged verdict and remedy) on a reply whose gate saw a diverged land ref."""
    token = _LAND_REF_FLAG.set(None)
    try:
        reply = _gate_body_core(params, repo_root)
        flag = _LAND_REF_FLAG.get()
    finally:
        _LAND_REF_FLAG.reset(token)
    if flag is not None and isinstance(reply, dict) and "error" not in reply:
        reply = {**reply, "land_ref": flag}
    return reply


def _gate_body_core(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.ask_gate": params `sizing_path` (str, required), `writes` (list[str]), `baton` (str),
    `record` (object: kind exit_criterion, apm_ruling, ruling_ref, statement?; or kind xl_exit, xl_exit,
    em_rationale, ruling_ref; or kind
    design_approval, board_url, pm_ruling, ruling_ref: the canvas board link and the PM's verbatim approval,
    echoed in `recorded` and not stored),
    `run_id` (str: the warp run asking), `cross_repo_approved` (bool) and `session_id` (str): the stage params
    for a ledger-resume verdict or an S verdict with `resume_plan`, which with `run_id` gains `manifest_handle` (the
    `{path, sha256, bytes}` handle over the `manifest.json` that staging `resume_ledger.plan`, or `resume_plan`
    limited to `resume_rows`, wrote) or, on a stage refusal, `manifest` = `{error}`; no other verdict carries
    either key.

    `require_live_token` (bool): with `run_id`, replies a refusal halt naming the fire call when the run's
    token is not live, before the run binds or spends anything; the script sets it when it holds a token.

    `route_override_reason` (str): why the sizing routes against the run's `route-preference.json`; with a
    `run_id` whose record holds a preference it is written to `em_analysis`, and a divergence with no reason
    on the call or the sizing replies a refusal halt. Every other bound reply, halted or armed, carries
    `route_verdict` (`route_preference.route_verdict`: pushback with the reason on a divergence, independent
    with the sizing's `premise.evidence` on a match) when the run's preference names a route.

    With `run_id`, the run is bound to the sizing first (`_bind_run`), whatever the verdict, and a bound
    run's reply carries `sizing_path`: the sizing the run is bound to, repo-relative and forward-slash
    (absent without `run_id` and on a refused bind). A non-halted verdict that minted a baton records its
    path in the run's `run-baton.json` (a refused write leaves the run unrecorded, the verdict standing). With
    `record`, writes that ruling through its single writer, then gates the sizing as it stands and
    adds `recorded` {ok, error?, pm_ruling?, ruling_ref?} to the reply; a refused write still returns the verdict. Replies
    `GateVerdict.to_json()`; a malformed request replies `{"error": str}` and writes nothing.
    """
    if repo_root is None:
        return {"error": "dispatch.ask_gate requires repo_root"}
    refusal = validate_params("dispatch.ask_gate", params, _PARAMS)
    if refusal is not None:
        return refusal
    if params.get("run_id"):
        from coordinator_core.ops.dispatch_emit.requirements_ledger import HandoverPending
        from coordinator_core.warm import breadcrumb as _breadcrumb

        pending_secs = _breadcrumb.handover_pending_remaining_secs()
        if pending_secs > 0.0:
            return HandoverPending(pending_secs).reply
    record = params.get("record")
    if record is not None:
        refusal = _record_refusal(record)
        if refusal is not None:
            return {"error": refusal}
    sizing_rel = params["sizing_path"]
    writes = params.get("writes") or []
    root = main_worktree_root(Path(repo_root))
    if params.get("run_id"):
        stopped = _landed_run_stop(root, params["run_id"])
        if stopped is not None:
            return stopped.to_json()
        from coordinator_core.ops.dispatch_emit import upstream_behind

        try:
            sizing = load_sizing(root, sizing_rel)
        except (SizingFireRefused, OSError, ValueError):
            sizing = None
        coordination_route = _coordination_route(params, sizing or {}) if record is None else None
        if coordination_route:
            return _coordination_gate(root, params, sizing, coordination_route)
        behind = upstream_behind.check(root, self_merge=False)
        if behind.state == upstream_behind.DIVERGED:
            _LAND_REF_FLAG.set({
                "state": behind.state, "ahead": behind.ahead, "behind": behind.behind,
                "upstream": behind.upstream, "verdict": behind.refusal, "remedy": behind.remedy,
            })
        elif behind.refusal is not None:
            return _refuse(behind.refusal).to_json()
    declared = [w for w in params.get("declared_writes") or [] if isinstance(w, str) and w.strip()]
    unresolved = [
        w for w in unresolved_writes(root, [*writes, *declared])
        if w in unresolved_writes(Path(repo_root), [w])
    ]
    if unresolved:
        return _refuse(
            "writes entries that do not resolve in the target repo (a new file needs an existing parent "
            "directory; a subproject-relative path needs its subproject prefix): " + ", ".join(unresolved)
        ).to_json()
    if declared:
        writes = list(dict.fromkeys([*writes, *declared]))
        if params.get("run_id"):
            import json as _json
            from coordinator_core.ops.dispatch_emit.requirements_ledger import LedgerRefused, run_dir as _run_dir
            from coordinator_core.ops.dispatch_emit.sizing_xs_mint import ledger_named_test_files

            try:
                declared = list(dict.fromkeys([*declared, *ledger_named_test_files(load_sizing_effective(root, sizing_rel), root)]))
            except (SizingFireRefused, OSError):
                pass
            try:
                _dir = _run_dir(root, params["run_id"])
                _dir.mkdir(parents=True, exist_ok=True)
                (_dir / "declared_writes.json").write_text(_json.dumps(declared), encoding="utf-8", newline="\n")
            except (LedgerRefused, OSError):
                pass
    if params.get("run_id") or record is not None:
        from coordinator_core.ops.dispatch_emit import requirements_ledger

        try:
            held = _clear_held_lock(root, requirements_ledger._sizing_path(root, sizing_rel))
        except requirements_ledger.LedgerRefused:
            held = None
        if held is not None:
            return held.to_json()
    route_verdicts: list = []
    if params.get("run_id"):
        # A refire's refusal returns before the verdict writes its own snapshot; the prior attempt's must not outlive it.
        _clear_resume_snapshot(root, params["run_id"])
    if params.get("run_id") and params.get("require_live_token"):
        from coordinator_core.ops.dispatch_emit import run_token

        if not run_token.is_live(root, params["run_id"]):
            _mark_token_spent(root, params["run_id"])
            return _refuse(
                f"run token for {params['run_id']} is spent or gone (a run that halted or ended no longer "
                "holds one), so this refire could land nothing. This run is retired; the call mints a "
                f"fresh run id and token carrying its revise notes: {fire_command(sizing_rel)}. "
                "For a Codex EM, put the existing sizing path in the sizing field of "
                "the submit params alongside the current EM identity and cwd, then use "
                "coordinator-invoke engine_ask.submit --params-file .coordinator-local/em-submit.json.",
            ).to_json()
    if params.get("run_id"):
        refused = _bind_run(
            root, params["run_id"], sizing_rel, route_override_reason=params.get("route_override_reason"),
            verdict_sink=route_verdicts,
        )
        if refused is not None:
            return _refuse(refused).to_json()
        stamp_plan_phase(root, params["run_id"])
        _queue_index_refresh(root)
        try:
            touch_run_activity(record_dir(root, params["run_id"]))
        except (ValueError, OSError):
            pass
    _credit_split_predecessors(root, sizing_rel)
    try:
        _credit_evidenced_predecessors(root, params.get("run_id"))
    except (OSError, ValueError):
        pass  # best-effort credit: an unreadable record credits nothing and the gate verdict below stands
    recorded = _write_record(root, sizing_rel, record) if record is not None else None
    landed: list = []
    kept: list = []
    phases: list = []
    held: list = []
    reasons: list = []
    declined: list = []
    verdict = gate(
        root, sizing_rel, writes=writes, baton=params.get("baton"),
        mint_design_rows=bool(params.get("run_id")), landed_sink=landed, run_id=params.get("run_id"),
        kept_sink=kept, phase_sink=phases, held_sink=held, reasons_sink=reasons, em_size=params.get("em_size"),
        family=params.get("family"), declined_sink=declined,
    )
    if landed and verdict.halt is None and verdict.resume_plan and verdict.resume_rows:
        _stamp_landed_rows(root, verdict.resume_plan, landed)
    if params.get("run_id"):
        promoted = _record_resume_snapshot(
            root, params["run_id"], verdict, *(kept[0] if kept and verdict.halt is None else ((), None)),
            held=held, reasons=reasons, sizing_rel=sizing_rel,
        )
        if promoted:
            if verdict.resume_ledger is not None and not verdict.resume_rows:
                unlanded = list(verdict.resume_ledger.get(RESUME_LEDGER_UNLANDED_FIELD) or ())
                verdict = replace(verdict, resume_ledger={
                    **verdict.resume_ledger, RESUME_LEDGER_UNLANDED_FIELD: [*unlanded, *promoted],
                })
            else:
                verdict = replace(verdict, resume_rows=[*(verdict.resume_rows or ()), *promoted])
        # XS carries the caller's baton (validated in _arm_verdict) instead of minting one.
        if verdict.baton:
            claimed = verdict.baton["path"]
        elif verdict.arm == ARM_XS and params.get("baton") and _xs_baton_is_own(root, sizing_rel, params["baton"]):
            claimed = params["baton"]
        else:
            claimed = None
        if verdict.halt is None and claimed:
            try:
                write_run_baton(root, params["run_id"], claimed)
            except (OSError, ValueError):
                pass
    out =(replace(verdict, recorded=recorded) if recorded is not None else verdict).to_json()
    if phases and verdict.halt is None:
        from coordinator_core.ops.dispatch_emit import phase_ledger

        out[phase_ledger.RESUME_PHASES_FIELD] = phases[0]
    if declined:
        out["research_declined"] = declined[0]
    if route_verdicts:
        from coordinator_core.ops.dispatch_emit import route_preference as rp

        out[rp.ROUTE_VERDICT_KEY] = route_verdicts[0]
    if params.get("run_id"):
        from coordinator_core.ops.dispatch_emit import run_token

        out["sizing_path"] = run_token.normalize_sizing_rel(root, sizing_rel)
    if params.get("run_id") and verdict.halt is None:
        from coordinator_core.ops.dispatch_emit.halted_run import halted_ask_run_for
        from coordinator_core.ops.dispatch_emit.refire_noop import unchanged_holder_reason

        held_run = halted_ask_run_for(root, sizing_rel)
        _consume_recorded_plan_park(root, params["run_id"], held_run, verdict.resume_plan)
        held_reason = (
            unchanged_holder_reason(root, held_run, verdict.resume_plan) if held_run and held_run != params["run_id"] else None
        )
        if held_reason is not None:
            out["halt"] = {"kind": HALT_REFUSAL, "reason": held_reason}
            return out
        if verdict.resume_ledger is not None:
            unlanded =list(verdict.resume_ledger.get(RESUME_LEDGER_UNLANDED_FIELD) or [])
            plan_rel, ledger_resume, only_rows = verdict.resume_ledger["plan"], True, unlanded
            out["resume_ledger"][RESUME_LEDGER_ARM_FIELD] = verdict.arm
        elif (
            (verdict.arm == ARM_S or (verdict.arm == ARM_M_PLUS and verdict.resume_ready))
            and verdict.resume_plan
            and verdict.resume_rows is not None
        ):
            # An empty resume_rows stages no rows (all landed); None would re-stage every row.
            # Trap: with no snapshot, stage() reads an empty set as the plan's open rows.
            plan_rel, ledger_resume, only_rows = verdict.resume_plan, False, list(verdict.resume_rows)
        else:
            if verdict.resume_plan and verdict.resume_rows:
                stale = _release_stale_receipt(
                    root, params["run_id"], verdict.resume_rows, verdict.resume_plan
                )
                if stale:
                    out["restage_rows"] = stale
            return out
        from coordinator_core.ops.dispatch_emit.ask_contract import (
            PARK_SOURCE_REPLY_KEY,
            STOP_AFTER_PLAN,
            stamp_run_stage,
        )
        from coordinator_core.ops.dispatch_emit.ask_stage import _consume_park_marker

        park_source = _consume_park_marker(root, params["run_id"])
        if park_source is not None:
            stamp_run_stage(root, params["run_id"], "halted")
            out[_PARKED_REPLY_KEY] = STOP_AFTER_PLAN
            out["plan_path"] = plan_rel
            out[PARK_SOURCE_REPLY_KEY] = park_source
            return out
        try:
            if ledger_resume:
                only_rows = _spine_resume_rows(root, plan_rel, only_rows, out["resume_ledger"])
            if ledger_resume and verdict.arm in (ARM_XS, ARM_S):
                derived = _derive_resume_rows(root, plan_rel, out["resume_ledger"])
                out["resume_ledger"][RESUME_LEDGER_DERIVED_FIELD] = derived
                only_rows = [*only_rows, *(d for d in derived if d not in only_rows)]
            manifest = stage(
                root,
                run_id=params["run_id"],
                plan_rel=plan_rel,
                writes=writes,
                cross_repo_approved=bool(params.get("cross_repo_approved")),
                session_id=params.get("session_id") or None,
                commit_sizing_rel=sizing_rel,
                ledger_resume=ledger_resume,
                only_rows=only_rows,
            )
            if ledger_resume:
                from coordinator_core.ops.dispatch_emit.ledger_remaining_paths import (
                    PlanRowsUnreadable,
                    plan_rows_serving,
                    remaining_leg_plan,
                )
                from coordinator_core.git.tracked_case import tracked_spelling

                resume_out = out["resume_ledger"]
                try:
                    plan_writes = plan_rows_serving(root / plan_rel, resume_out.get("blocking") or [])
                except PlanRowsUnreadable as exc:
                    raise AskStageError(str(exc)) from exc
                plan_writes = [
                    *plan_writes,
                    *(w for w in _staged_rows_writes(root, plan_rel, only_rows) if w not in plan_writes),
                ]
                resume_out[RESUME_LEDGER_LEG_FIELD] = remaining_leg_plan(
                    resume_out.get(RESUME_LEDGER_REMAINING_FIELD) or {},
                    resume_out.get(RESUME_LEDGER_NOTES_FIELD) or [],
                    manifest.rows,
                    resume_out.get("blocking") or [],
                    list(manifest.doc_writes),
                    out.get("sizing_path") or sizing_rel,
                    root,
                    plan_writes=plan_writes,
                    arm=verdict.arm,
                    spelling=functools.partial(tracked_spelling, root),
                    exclude=resume_out.get(RESUME_EXCLUDE_FIELD) or (),
                )
                from coordinator_core.ops.dispatch_emit.ledger_remaining_paths import serving_rows
                from coordinator_core.ops.dispatch_emit.refire_noop import (
                    identical_rehalt_reason,
                    order_revised_since_halt,
                    same_reason_rehalt,
                    unserved_blocking_reason,
                )

                leg = resume_out[RESUME_LEDGER_LEG_FIELD]
                # A dispatch leg with no writes carries no work unless a note asks for the re-plan
                # leg, and a note releases the predicate on its own.
                # An all-landed resume is the register's first judgment of landed work, not a repeat
                # of a halt, so it never meets the identical-rehalt refusal.
                rehalt = None
                same_of = None
                if resume_out.get(RESUME_LEDGER_KIND_FIELD) != ALL_LANDED_HALT_KIND:
                    same_of = same_reason_rehalt(root, str(resume_out.get("run_id") or ""), resume_out)
                if same_of is not None:
                    _record_same_reason_of(root, str(resume_out.get("run_id")), same_of)
                    rehalt = _arm_same_reason_route(root, plan_rel, resume_out, leg)
                if (
                    resume_out.get(RESUME_LEDGER_KIND_FIELD) != ALL_LANDED_HALT_KIND
                    and rehalt is None
                    and leg.get("action") != LEG_FIXER
                ):
                    rehalt = identical_rehalt_reason(
                        resume_out, manifest.rows, manifest.owed, manifest.gated,
                        derived if verdict.arm in (ARM_XS, ARM_S) else [],
                        leg if leg.get("writes") else None,
                    ) or (
                        None
                        if manifest.rows
                        else unserved_blocking_reason(
                            resume_out,
                            serving_rows(root / plan_rel, resume_out.get("blocking") or []),
                            order_revised_since_halt(root, str(resume_out.get("run_id") or ""), sizing_rel),
                        )
                    )
                if rehalt is not None:
                    ask_stage_receipt.vouch_gate(root, record_dir(root, params["run_id"]))
                    out["halt"] = {"kind": HALT_REFUSAL, "reason": rehalt}
                    return out
            stamp = stamp_plan_executing(root, plan_rel)
            out["manifest_handle"], twin_rel = reply_sidecar.handle_and_twin(
                root, record_dir(root, params["run_id"]) / "manifest.json", source_receipt=out
            )
            if twin_rel is not None:
                out["twin_path"] = twin_rel
            ask_stage_receipt.write_gate(record_dir(root, params["run_id"]), out["manifest_handle"])
            if stamp["outcome"] != "unchanged":
                out[PLAN_EXECUTING_STAMP_KEY] = stamp
            if ledger_resume:
                import json

                from coordinator_core.atomic_replace import atomic_write_bytes
                from coordinator_core.ops.dispatch_emit.ask_contract import LEG_FOOTPRINT_FILE
                from coordinator_core.session.declared_writes import declare_write

                footprint = record_dir(root, params["run_id"]) / LEG_FOOTPRINT_FILE
                declare_write(str(footprint))
                atomic_write_bytes(
                    footprint,
                    (json.dumps(resume_out[RESUME_LEDGER_LEG_FIELD], indent=2) + "\n").encode("utf-8"),
                )
        except StageWaiting as exc:
            if ask_stage_receipt.partial(record_dir(root, params["run_id"])):
                ask_stage_receipt.vouch_gate(root, record_dir(root, params["run_id"]))
            wait = exc.wait
            out.pop("manifest", None)
            out[_PARKED_REPLY_KEY] = STAGE_WAIT_PARKED
            out["waiting"] = {
                "blockers": wait["blockers"],
                "deadline": wait["deadline"],
                "last_activity": wait.get("last_activity") or {},
            }
            out["remedy"] = f"A blocker with old last activity known dead: {release_remedy(wait['blockers'])}."
        except (AskStageError, SizingFireRefused, reply_sidecar.ReplySidecarError) as exc:
            if ask_stage_receipt.partial(record_dir(root, params["run_id"])):
                ask_stage_receipt.vouch_gate(root, record_dir(root, params["run_id"]))
            out["manifest"] = {"error": str(exc)}
            if ledger_resume:
                out["resume_ledger"][RESUME_LEDGER_LEG_FIELD] = {
                    "action": LEG_REFUSE, "writes": [], "unwritable": [], "reason": str(exc),
                }
                if "approve_cross_repo_write" in str(exc):
                    halt = _same_reason_owner_halt(root, plan_rel, out["resume_ledger"], str(exc))
                    if halt is not None:
                        out["halt"] = halt
    return out


LEG_FIXER = "fixer"
SAME_REASON_OF_FIELD = "same_reason_of"
OWNER_ROUTE_FIELD = "owner_route"


def _record_same_reason_of(root: Path, halted_run_id: str, earlier_run_id: str) -> None:
    """Stamp `same_reason_of: <earlier run>` on the still-`halted` marker of `halted_run_id`, through the
    one halt writer; any other marker state, or an unreadable marker, is left untouched."""
    from coordinator_core.ops.dispatch_emit import halted_run

    rd = record_dir(root, halted_run_id)
    try:
        payload = json.loads((rd / halted_run.HALTED_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if (
        not isinstance(payload, dict)
        or payload.get("status") != halted_run.STATUS_HALTED
        or payload.get(SAME_REASON_OF_FIELD) == earlier_run_id
    ):
        return
    halted_run._write(rd, {**payload, SAME_REASON_OF_FIELD: earlier_run_id})


def _arm_same_reason_route(root: Path, plan_rel: str, resume_out: dict, leg: dict) -> Optional[str]:
    """Turn a same-reason refire into a fixer leg or an owner route instead of a refire.

    Spine rows serving the blocking ids whose writes stay in the repo arm `leg` as `fixer`
    (`remaining` carries their ids' lines, their writes join the footprint); rows with a write outside
    the repo are listed in `resume_out["owner_route"]` as `{row, owner, writes}`, the owner being the
    foreign checkout's `owning_repo_default`. Returns a halt reason only when every serving row is
    foreign (nothing in-repo to fix: the owner route is the outcome); None otherwise, leaving `leg`
    untouched when no spine row serves the blocking ids."""
    from coordinator_core.backlog_grind_assemble.legacy_row_normalize import owning_repo_default
    from coordinator_core.ops.dispatch_emit.cross_repo_write_refusal import (
        paths_outside_repo_root,
        sibling_write,
    )
    from coordinator_core.ops.dispatch_emit.ledger_remaining_paths import PlanRowsUnreadable, serving_rows

    blocking = list(resume_out.get("blocking") or [])
    try:
        serving = serving_rows(root / plan_rel, blocking)
    except PlanRowsUnreadable:
        return None
    if not serving:
        return None
    local_rows: list[dict] = []
    routes: list[dict] = []
    foreign_ids: set[str] = set()
    local_ids: set[str] = set()
    for row in serving:
        declared = row.get("writes") or []
        writes = [w for w in ([declared] if isinstance(declared, str) else declared) if isinstance(w, str)]
        foreign = paths_outside_repo_root(writes, root)
        ids = {str(r) for r in row.get("register_rows") or ()}
        if foreign and len(foreign) == len(writes):
            owners = []
            for w in foreign:
                hit = sibling_write(w, root)
                owner = owning_repo_default(hit[0], hit[1]) if hit else ""
                if owner not in owners:
                    owners.append(owner)
            routes.append({"row": str(row.get("id")), "owner": ", ".join(o for o in owners if o), "writes": foreign})
            foreign_ids |= ids
        else:
            local_rows.append(row)
            local_ids |= ids
    if routes:
        resume_out[OWNER_ROUTE_FIELD] = routes
    if not local_rows:
        owners = ", ".join(sorted({r["owner"] for r in routes if r["owner"]})) or "its owning repo"
        return (
            "same reason as an earlier halt and every row serving "
            + ", ".join(str(b) for b in blocking)
            + f" writes outside this repo: route to {owners} "
            + "(" + ", ".join(r["row"] for r in routes) + "), not a refire."
        )
    remaining = resume_out.get(RESUME_LEDGER_REMAINING_FIELD) or {}
    fixer_remaining = {
        b: list((remaining.get(b) or {}).get("remaining") or [])
        for b in blocking
        if b not in foreign_ids or b in local_ids
    }
    leaving = set(paths_outside_repo_root(list(leg.get("writes") or []), root))
    writes = [w for w in leg.get("writes") or [] if w not in leaving]
    for row in local_rows:
        declared = row.get("writes") or []
        declared = [w for w in ([declared] if isinstance(declared, str) else declared) if isinstance(w, str)]
        leaving.update(paths_outside_repo_root(declared, root))
        for w in declared:
            if w not in writes and w not in leaving:
                writes.append(w)
    leg.update(
        {
            "action": LEG_FIXER,
            "writes": writes,
            "remaining": fixer_remaining,
            "rows": [str(r.get("id")) for r in local_rows],
            "reason": "same reason as an earlier halt: a fixer leg lands the remaining work, not a refire",
        }
    )
    return None


def _same_reason_owner_halt(root: Path, plan_rel: str, resume_out: dict, stage_error: str) -> Optional[dict]:
    """The owner-route halt for a same-reason refire whose staging refused an unapproved sibling-repo write,
    else None; records `same_reason_of` and `owner_route` as a side effect."""
    from coordinator_core.ops.dispatch_emit.refire_noop import same_reason_rehalt

    if resume_out.get(RESUME_LEDGER_KIND_FIELD) == ALL_LANDED_HALT_KIND:
        return None
    same_of = same_reason_rehalt(root, str(resume_out.get("run_id") or ""), resume_out)
    if same_of is None:
        return None
    _record_same_reason_of(root, str(resume_out.get("run_id")), same_of)
    reason = _arm_same_reason_route(root, plan_rel, resume_out, {})
    routes = resume_out.get(OWNER_ROUTE_FIELD) or []
    if not routes:
        return None
    owners = ", ".join(sorted({r["owner"] for r in routes if r["owner"]})) or "its owning repo"
    return {
        "kind": HALT_REFUSAL,
        "reason": reason
        or f"same reason as an earlier halt; route {', '.join(r['row'] for r in routes)} to {owners}, not a refire: {stage_error}",
    }


def _consume_recorded_plan_park(root: Path, run_id: str, held_run: Optional[str], plan_rel: Optional[str]) -> list[str]:
    """Unlink the live `stop_after=plan` marker of `run_id` and of a parked run it resumes, returning the run ids
    unlinked, when a predecessor's own halt is a stop-after park with its plan recorded.

    A resume of that run stages: the park it recorded is consumed, so the inherited marker is not re-applied.
    A park waiting on external blockers (a stage-wait record's refs) is not a stop-after park and is left alone.
    Never raises: a run that cannot be read consumes nothing."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import (
        HALT_PARKED,
        LINEAGE_KEYS,
        STOP_AFTER_FILE,
        STOP_AFTER_KEY,
        STOP_AFTER_PLAN,
        stop_after_plan_live,
    )

    def read(rid: str) -> "tuple[Optional[Path], dict]":
        try:
            rd = record_dir(root, rid)
        except ValueError:
            return None, {}
        return rd, halted_run._read(rd) or {}

    try:
        own_dir, _ = read(run_id)
        linked = []
        if own_dir is not None:
            try:
                run_json = json.loads((own_dir / "run.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                run_json = {}
            linked = [v for k, v in (run_json.items() if isinstance(run_json, dict) else ()) if k in LINEAGE_KEYS and isinstance(v, str)]
        parked_dirs = []
        for rid in dict.fromkeys([run_id, *linked, *([held_run] if held_run else [])]):
            rd, marker = read(rid)
            if rd is None or marker.get("halted") != HALT_PARKED or not (plan_rel or marker.get("plan_rel")):
                continue
            if halted_run._parked_waits_on(rd) != {STOP_AFTER_KEY: STOP_AFTER_PLAN}:
                continue
            parked_dirs.append((rid, rd))
        if not parked_dirs:
            return []
        consumed = []
        for rid, rd in [*parked_dirs, *([(run_id, own_dir)] if own_dir is not None else [])]:
            if rid in consumed or not stop_after_plan_live(rd):
                continue
            try:
                (rd / STOP_AFTER_FILE).unlink()
                consumed.append(rid)
            except OSError:
                pass
        return consumed
    except Exception:  # noqa: BLE001 -- an unreadable record consumes nothing; the stage parks as before
        return []


def _stale_write_rows(root: Path, plan_rel: str, manifest: dict, open_rows: Sequence[str]) -> list[str]:
    """Open staged rows whose recorded writes omit a write the plan row lists now.

    A kept (`kept_from`) or stranded-adopting row replays its own receipt and is skipped. A recorded
    superset (test widening) is not stale. An unreadable plan: `[]`."""
    from coordinator_core.frontmatter.body_blocks import LocateStatus
    from coordinator_core.ops.plan_tasks_render import load_rows

    try:
        loaded = load_rows((root / plan_rel).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if loaded.status is not LocateStatus.LOCATED:
        return []

    def _norm(paths) -> set[str]:
        return {str(p).replace("\\", "/") for p in paths or [] if isinstance(p, str)}

    current = {str(r.get("id")): _norm(r.get("writes")) for r in loaded.rows if isinstance(r, dict)}
    wanted = set(open_rows)
    stale = []
    for rec in manifest.get("rows") or []:
        if not isinstance(rec, dict) or rec.get("kept_from") or rec.get("adopts_stranded"):
            continue
        rid = str(rec.get("id"))
        if rid in wanted and not current.get(rid, set()) <= _norm(rec.get("writes")):
            stale.append(rid)
    return stale


def _release_stale_receipt(
    root: Path, run_id: str, open_rows: Sequence[str], plan_rel: Optional[str] = None
) -> list[str]:
    """Open rows the run's recorded manifest neither stages nor accounts for (owed, gated, retired),
    plus staged rows whose recorded writes omit a current plan-row write (`plan_rel` given).

    When there are any, the stage receipt is rewritten as a gate receipt so the next `dispatch.ask_stage`
    on the run re-stages instead of replaying a stale manifest. Absent manifest or
    receipt, or an unreadable manifest: `[]`, nothing touched."""
    try:
        record = record_dir(root, run_id)
        manifest = json.loads((record / ask_stage_receipt.MANIFEST_NAME).read_bytes().decode("ascii"))
    except (OSError, ValueError):
        return []
    if not isinstance(manifest, dict) or not (record / ask_stage_receipt.RECEIPT_NAME).is_file():
        return []
    accounted = {str(r.get("id")) for key in ("rows", "owed", "gated") for r in manifest.get(key) or [] if isinstance(r, dict)}
    accounted |= {str(i) for i in manifest.get("retired_resume_rows") or []}
    missing = sorted(set(open_rows) - accounted)
    if plan_rel:
        missing = sorted({*missing, *_stale_write_rows(root, plan_rel, manifest, open_rows)})
    if missing:
        ask_stage_receipt.write_gate(record, reply_sidecar.handle_for(root, record / ask_stage_receipt.MANIFEST_NAME))
    return missing


def _staged_rows_writes(root: Path, plan_rel: str, row_ids: Sequence[str]) -> list[str]:
    """Declared `writes` of the plan rows a ledger resume stages, so a row added since the halt that
    serves no blocking id still joins the ledger leg's footprint. Unreadable plan: no paths."""
    from coordinator_core.frontmatter.body_blocks import LocateStatus
    from coordinator_core.ops.dispatch_emit.spine_read import load_rows_memo

    try:
        loaded = load_rows_memo((root / plan_rel).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return []
    if loaded.status is not LocateStatus.LOCATED:
        return []
    want = set(row_ids)
    out: list[str] = []
    for row in loaded.rows:
        if not isinstance(row, dict) or row.get("id") not in want:
            continue
        declared = row.get("writes") or []
        for w in [declared] if isinstance(declared, str) else declared:
            if isinstance(w, str) and w not in out:
                out.append(w)
    return out


def _spine_resume_rows(root: Path, plan_rel: str, entries: Sequence[str], resume_out: dict) -> list[str]:
    """`entries` with every ledger item named by one replaced by the open spine rows serving it.

    An entry is a ledger item when it, or its text before the first `:`, is one of the resume's
    blocking, rulable or ledger item ids. A spine id passes through, and so does an entry no
    ledger item names, so `ask_stage` still refuses a genuinely unknown id. Of the open rows serving
    an item, those the ledger lists unlanded win, so a landed row is not re-staged; it stays in
    `blocking` for `_derive_resume_rows` and the replan leg. An item no open spine row serves is dropped, so
    entries that all drop yield an empty list.
    """
    from coordinator_core.frontmatter.body_blocks import LocateStatus
    from coordinator_core.ops.dispatch_emit import ledger_remaining_paths as lrp
    from coordinator_core.ops.dispatch_emit.spine_read import drop_em_discharged
    from coordinator_core.ops.plan_tasks_render import load_rows

    items = {
        *(resume_out.get("blocking") or ()),
        *(resume_out.get("rulable_ids") or ()),
        *(resume_out.get("ledger_item_ids") or ()),
    }
    unlanded = set(resume_out.get(RESUME_LEDGER_UNLANDED_FIELD) or ())
    plan = root / plan_rel
    try:
        loaded = load_rows(plan.read_text(encoding="utf-8"))
        if loaded.status is not LocateStatus.LOCATED:
            raise lrp.PlanRowsUnreadable(f"plan {plan_rel} spine is {loaded.status.name}")
        spine = {str(r.get("id")) for r in loaded.rows if isinstance(r, dict)}
        out: list[str] = []
        for entry in entries:
            item = next((c for c in (entry, entry.split(":", 1)[0].strip()) if c in items), None)
            if entry in spine or item is None:
                out.append(entry)
                continue
            owing = [
                str(r.get("id")) for r in lrp.serving_rows(plan, [item]) if r.get("disposition", "open") == "open"
            ]
            owing = drop_em_discharged(plan, plan.read_text(encoding="utf-8"), loaded.rows, owing)
            out.extend([r for r in owing if r in unlanded] or owing)
    except (OSError, ValueError, lrp.PlanRowsUnreadable) as exc:
        raise AskStageError(str(exc)) from exc
    return list(dict.fromkeys(out))


def _derive_resume_rows(root: Path, plan_rel: str, resume_out: dict) -> list[str]:
    """Ids of the rows serving the resume's open ledger items, appended to the plan's spine.

    One `derive_ledger_rows` row per open item; an item already holding an open derived row from an
    earlier gate call reuses it. An underivable item, like a revise-minted item no plan row serves, is
    appended to `resume_out[unserved_rows]` and served by the ledger-replan leg; a derived row that
    cannot be written raises `AskStageError`. A plan outside `docs/plans` (an XS record spine) is written through the same locked
    rewrite `plan_tasks_mutate._add_task` applies.
    """
    from coordinator_core.frontmatter.body_blocks import LocateStatus
    from coordinator_core.git.tracked_case import tracked_spelling
    from coordinator_core.ops.dispatch_emit import ledger_remaining_paths as lrp
    from coordinator_core.ops.plan_tasks_render import load_rows

    plan = root / plan_rel
    blocking = list(resume_out.get("blocking") or [])
    try:
        loaded = load_rows(plan.read_text(encoding="utf-8"))
        if loaded.status is not LocateStatus.LOCATED:
            raise lrp.PlanRowsUnreadable(f"plan {plan_rel} spine is {loaded.status.name}")
        spine = [r for r in loaded.rows if isinstance(r, dict)]
        serving = {b: lrp.plan_rows_serving(plan, [b]) for b in blocking}
    except (OSError, ValueError, lrp.PlanRowsUnreadable) as exc:
        raise AskStageError(str(exc)) from exc
    reuse: dict[str, list[str]] = {}
    for row in spine:
        rid, item = str(row.get("id") or ""), (row.get("register_rows") or [None])[0]
        if rid.startswith(LEDGER_DERIVED_ROW_PREFIX) and item in blocking and row.get("disposition") == "open":
            reuse.setdefault(str(item), []).append(rid)
    unserved = resume_out.get(RESUME_LEDGER_UNSERVED_FIELD) or []
    todo = [b for b in blocking if b not in reuse and b not in unserved]
    rows, underivable = lrp.derive_ledger_rows(
        resume_out.get(RESUME_LEDGER_REMAINING_FIELD) or {},
        resume_out.get(RESUME_LEDGER_NOTES_FIELD) or [],
        todo,
        serving,
        [str(r.get("id")) for r in spine],
        root,
        spelling=functools.partial(tracked_spelling, root),
        exclude=resume_out.get(RESUME_EXCLUDE_FIELD) or (),
    )
    if underivable:
        resume_out[RESUME_LEDGER_UNSERVED_FIELD] = list(dict.fromkeys([*unserved, *underivable]))
    for row in rows:
        row = {**row, "surface": row["writes"][0], "queue_scope": "project"}
        error = _append_spine_row(root, plan_rel, row)
        if error:
            raise AskStageError(f"derived row {row['id']} not written: {error}")
    return [*(rid for ids in reuse.values() for rid in ids), *(r["id"] for r in rows)]


def _append_spine_row(root: Path, plan_rel: str, row: dict) -> Optional[str]:
    """Append `row` to the plan's spine; the refusal text, else None."""
    from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw
    from coordinator_core.ops import plan_tasks_mutate as ptm

    held = _held_lock_refusal(root, root / plan_rel)
    if held is not None:
        return held
    if (root / plan_rel).resolve().is_relative_to((root / "docs" / "plans").resolve()):
        reply = ptm._add_task(plan_rel, row, root, root)
        return None if reply.get("exit_code") == 0 else str(reply.get("error"))

    def mutate(old: str) -> str:
        found = ptm.locate_fenced_block(old)
        if found.status is not ptm.LocateStatus.LOCATED:
            raise MutateAbort(f"task spine is {found.status.name}")
        rows = ptm._parse_rows_or_abort(found.body, "add-task")
        if any(isinstance(r, dict) and r.get("id") == row["id"] for r in rows):
            raise MutateAbort(f"duplicate task id {row['id']!r}")
        return ptm._splice_body(old, found.span, ptm._dump_rows([*rows, row]))

    try:
        locked_rmw(root / plan_rel, mutate, repo_root=root, timeout=GATE_LOCK_WAIT_SECS)
    except (MutateAbort, LockTimeout, OSError) as exc:
        return str(exc.args[0]) if exc.args else str(exc)
    return None


def _stamp_landed_rows(root: Path, plan_rel: str, landed: Sequence) -> None:
    """Stamp each `(row id, landing sha)` row `coded` with that sha in the plan, so the premise
    check plan-blitz runs over the resumed plan does not re-verify rows a commit already landed.
    A stamp that would break the spine's source check, or an unreadable plan, is not written. No
    git spawn."""
    from coordinator_core.frontmatter.schema_validate import check_plan_tasks_source
    from coordinator_core.ops.dispatch_emit.plan_row_coding import flip_rows_coded
    from coordinator_core.session.claimed_write import replace_text

    plan = root / plan_rel
    try:
        text = plan.read_text(encoding="utf-8")
    except OSError:
        return
    updated = text
    for sha in dict.fromkeys(s for _, s in landed):
        updated, _ = flip_rows_coded(updated, {i for i, s in landed if s == sha}, sha)
    if updated == text:
        return
    if check_plan_tasks_source(updated) is not None and check_plan_tasks_source(text) is None:
        return
    replace_text(plan, updated)


#: Sentinel in a run's record dir: its gate found the run token spent, so the run did no work.
TOKEN_SPENT_FILE = "token-spent.json"


def _mark_token_spent(root: Path, run_id: str) -> None:
    """Leave `TOKEN_SPENT_FILE` in the run's record dir for `retire_token_spent_halt`, and drop the
    run's live-run index entry and claim markers; best-effort."""
    from coordinator_core.ops.dispatch_emit import live_run_index
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, safe_id

    if not safe_id(run_id):
        return
    try:
        live_run_index.remove(root, run_id)
    except Exception:  # noqa: BLE001
        pass
    try:
        target = Path(root) / RECORD_DIR_ROOT / run_id
        target.mkdir(parents=True, exist_ok=True)
        (target / TOKEN_SPENT_FILE).write_text("{}\n", encoding="utf-8", newline="\n")
    except OSError:
        pass


def token_spent(root: Path, run_id: str) -> bool:
    """True when the gate refused `run_id` for a spent run token: its record dir holds `TOKEN_SPENT_FILE`."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, safe_id

    return bool(safe_id(run_id)) and (Path(root) / RECORD_DIR_ROOT / run_id / TOKEN_SPENT_FILE).is_file()


def token_retired(root: Path, run_id: str) -> bool:
    """True when `run_id`'s run token is spent or stranded: the gate already refused it
    (`token_spent`), or it is not live and a claim or spent receipt shows a landing attempt took it.

    A run with no token record at all (never fired, or a halt that kept none) is not retired: its
    refire resumes it.

    A claim carrying a `deadline` still in the future is a lander in flight and is not retired; a
    claim without one cannot be told from a stranded one and reads as retired. A claim that could not be
    read may be a lander in flight and is not retired.
    """
    from coordinator_core.ops.dispatch_emit import run_token

    if token_spent(root, run_id):
        return True
    if not run_token._RUN_ID_RE.match(run_id or "") or run_token.is_live(root, run_id):
        return False
    claim = run_token._read_rec(root, run_id, claimed=True)
    if run_token.is_unreadable(claim):
        return False
    if claim is not None:
        deadline = claim.get("deadline")
        return not (isinstance(deadline, (int, float)) and time.time() <= deadline)
    return run_token._present(root, run_id, spent=True)


def reservation_spent(root: Path, run_id: str) -> bool:
    """True when a reserved run id (a fan-out slice's `ask_parent` pin) can no longer be emitted under:
    `token_retired`, or its token was consumed without landing (a retired receipt, no live record).
    A staged run holding no token record of any kind (live, claimed, receipt) also counts: it began and
    ended without leaving one. A reservation never fired has none of these and is kept."""
    from coordinator_core.ops.dispatch_emit import run_token

    if token_retired(root, run_id):
        return True
    if not run_token._RUN_ID_RE.match(run_id or "") or run_token.is_live(root, run_id):
        return False
    return run_token._present(root, run_id, retired=True) or _staged_without_token(root, run_id)


def _staged_without_token(root: Path, run_id: str) -> bool:
    """True when `run_id`'s `run-stage.json` reads `staged` and no claim is held: the run began, and its
    token is gone with no receipt, so nothing can still redeem it."""
    import json

    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_STAGE_FILE, safe_id

    if not safe_id(run_id) or run_token._read_rec(root, run_id, claimed=True) is not None:
        return False
    try:
        stage = json.loads((Path(root) / RECORD_DIR_ROOT / run_id / RUN_STAGE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(stage, dict) and stage.get("stage") == "staged"


#: Upper bound on `retire_token_spent_halt` passes over one sizing's halted runs; each pass retires at least one or stops.
_RETIRE_SPENT_HALT_MAX_PASSES = 32


def retire_token_spent_halt(root: Path, sizing_rel: str) -> Optional[str]:
    """Mark `resumed` the halted run of `sizing_rel` whose run token is spent (`token_retired`), so
    the next emit takes a fresh run id and script. Returns the retired run id, else None.

    Without this a refire re-emits the same id, the gate refuses the same way, and the refusal's own
    remedy loops. Every halted candidate is checked, not only the newest: an older spent halt would
    otherwise surface on the next refire. A halted run whose token is unspent keeps its id.
    """
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.halted_run import _halted_asks, halted_run_for, mark_resumed

    first: Optional[str] = None
    seen: set = set()
    for _ in range(_RETIRE_SPENT_HALT_MAX_PASSES):
        warp = halted_run_for(root, sizing_rel)
        progressed = False
        for run_id in ([warp] if warp else []) + list(_halted_asks(root, sizing_rel)):
            if run_id in seen:
                continue
            seen.add(run_id)
            if token_retired(root, run_id) and mark_resumed(record_dir(root, run_id)):
                first = first or run_id
                progressed = True
        if not progressed:
            break
    return first


def _clear_resume_snapshot(root: Path, run_id: str) -> None:
    from coordinator_core.ops.dispatch_emit import resume_snapshot

    resume_snapshot.clear(root, run_id)


def _record_resume_snapshot(
    root: Path, run_id: str, verdict: GateVerdict, kept: Sequence[str] = (), kept_run: Optional[str] = None,
    held: Sequence = (), reasons: Sequence = (), sizing_rel: str = "",
) -> list[str]:
    """Write the run's resume snapshot (the plan's row ids minus `resume_rows`, plus `held`) for a row
    or a ledger resume, else clear it, so a snapshot from an earlier gate call never outlives its
    verdict. Every spine entry counts, owed and gated rows included. One plan read, no git spawn.
    Returns the ids promoted into `resume_rows`: a row the EM named in `order_rows` (`run_order`) that
    is unfinished, held by no one and carries no reason, which the stage guard would otherwise refuse."""
    from coordinator_core.frontmatter.body_blocks import LocateStatus
    from coordinator_core.ops.dispatch_emit import resume_snapshot, run_order
    from coordinator_core.ops.dispatch_emit.spine_read import (
        NON_DISPATCHABLE_DISPOSITIONS,
        load_rows_memo,
        with_canonical_disposition,
    )

    plan_rel = verdict.resume_plan or ((verdict.resume_ledger or {}).get("plan") if verdict.resume_ledger else None)
    row_resume = bool(verdict.resume_plan and verdict.resume_rows)
    if verdict.halt is None and plan_rel and (row_resume or verdict.resume_ledger):
        plan = root / plan_rel
        try:
            result = load_rows_memo(plan.read_text(encoding="utf-8"))
        except OSError:
            result = None
        if result is not None and result.status is LocateStatus.LOCATED:
            ids = {r["id"] for r in result.rows if isinstance(r, dict) and isinstance(r.get("id"), str)}
            # A ledger resume stages exactly its unlanded rows; `ask_stage` reads this snapshot for any `only_rows`
            # call, so an empty resume set would drop every row from the stage.
            rows = verdict.resume_rows or tuple((verdict.resume_ledger or {}).get(RESUME_LEDGER_UNLANDED_FIELD) or ())
            not_to_run = ids - set(rows)
            reasoned = {i for i, _ in reasons} | {i for i, _ in held}
            dispatchable = {
                r["id"] for r in result.rows
                if isinstance(r, dict) and isinstance(r.get("id"), str)
                and with_canonical_disposition(r).get("disposition", "open") not in NON_DISPATCHABLE_DISPOSITIONS
            }
            promoted = [
                i for i in (run_order.read_for_sizing(root, run_id, sizing_rel) if sizing_rel else ())
                if i in not_to_run and i in dispatchable and i not in reasoned
            ]
            promoted = list(dict.fromkeys(promoted))
            rows = (*rows, *promoted)
            not_to_run -= set(promoted)
            resume_snapshot.write(
                root, run_id, plan_rel, not_to_run, rows, kept=kept, kept_run=kept_run, held=held,
                reasons={i: r for i, r in reasons if i in not_to_run},
            )
            return promoted
    resume_snapshot.clear(root, run_id)
    return []


def _bind_run(
    root: Path, run_id: str, sizing_rel: str, route_override_reason: Optional[str] = None,
    verdict_sink: Optional[list] = None,
) -> Optional[str]:
    """Bind the run to the sizing it is gating: the sizing's requirement_register takes the PM's
    words, the raw ask (a relayed ask under its own origin) and any queued revision
    (`requirements_ledger.bind`), and the run's token record names the sizing, so
    `run_token.run_owns_sizing` claims it and nothing else. The refusal text when the
    requirements cannot be recorded, else None."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import ASK_TEXT_FILE, RELAYED_ASK_FILE

    def _text(path: Path) -> Optional[str]:
        return path.read_text(encoding="utf-8") if path.is_file() else None

    try:
        run_dir = requirements_ledger.run_dir(root, run_id)
        requirements_ledger.bind(
            root, run_id, sizing_rel,
            ask_text=_text(run_dir / ASK_TEXT_FILE), relayed_text=_text(run_dir / RELAYED_ASK_FILE),
        )
    except (requirements_ledger.LedgerRefused, OSError) as exc:
        return f"requirements: {exc}"
    refused = _bind_route_preference(root, run_id, sizing_rel, route_override_reason, verdict_sink)
    if refused is not None:
        return refused
    run_token.bind_sizing(root, run_id, sizing_rel)
    return None


def _bind_route_preference(
    root: Path, run_id: str, sizing_rel: str, route_override_reason: Optional[str],
    verdict_sink: Optional[list] = None,
) -> Optional[str]:
    """Record the run's EM route preference on the sizing's `em_analysis`; the refusal text when the
    sizing routes against it with no stated reason, else None. Writes nothing when the sizing already
    holds the values, and nothing for a run with no `route-preference.json`. `verdict_sink`, when
    given, receives `route_preference.route_verdict` for the sizing as read, written or not; it
    stays empty on a refusal or a failed write."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger, route_preference as rp

    record = requirements_ledger.run_dir(root, run_id) / rp.ROUTE_PREFERENCE_FILE
    if not record.is_file():
        return None
    try:
        pref = rp.from_json(record.read_text(encoding="utf-8"))
    except OSError:
        return None
    if pref.is_empty():
        return None
    reason = route_override_reason.strip() if isinstance(route_override_reason, str) else ""

    import yaml

    from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw

    def mutate(old: str) -> str:
        doc = _yaml_safe_load(old) or {}
        em = doc.get("em_analysis")
        em = dict(em) if isinstance(em, dict) else {}
        route = effective_route(doc)
        held = em.get(rp.ROUTE_OVERRIDE_REASON_KEY)
        held = held.strip() if isinstance(held, str) else ""
        want = {**em, **rp.to_em_analysis(pref)}
        if isinstance(route, str) and route and rp.diverges(pref, route):
            if not (reason or held):
                raise MutateAbort(
                    f"route_override_reason: the sizing routes {route} against route_preference "
                    f"{pref.route_preference}; state why in route_override_reason."
                )
            if reason:
                want[rp.ROUTE_OVERRIDE_REASON_KEY] = reason
        if verdict_sink is not None:
            premise = doc.get("premise")
            evidence = premise.get("evidence") if isinstance(premise, dict) else None
            found = rp.route_verdict(
                pref, route, reason=reason or held or None,
                basis=evidence if isinstance(evidence, str) else None,
            )
            verdict_sink[:] = [found] if found is not None else []
        if want == em:
            return old
        doc["em_analysis"] = want
        crlf = "\r\n" in old
        text = yaml.safe_dump(doc, default_flow_style=False, sort_keys=False, allow_unicode=True, width=100000)
        text = recite_marked_paths(old, text)
        text = requirements_ledger._validated(text)
        return text.replace("\n", "\r\n") if crlf else text

    try:
        locked_rmw(
            requirements_ledger._sizing_path(root, sizing_rel), mutate, repo_root=Path(root),
            timeout=GATE_LOCK_WAIT_SECS,
        )
    except MutateAbort as exc:
        if verdict_sink is not None:
            verdict_sink.clear()
        return str(exc.args[0]) if exc.args else "route preference write refused"
    except (LockTimeout, requirements_ledger.LedgerRefused, OSError) as exc:
        if verdict_sink is not None:
            verdict_sink.clear()
        return f"route_preference: {exc}"
    return None
