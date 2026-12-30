"""workflow.revise: a warp `--ask` run's PM requirements, held as rows of its sizing's
`requirement_register` -- the one list of what the PM asked, which `sizing-assemble --register`,
plan `register_claims` and the terminal judge already read.

A run is ledger-bearing once the emit writes `RECORD_DIR_ROOT/<run_id>/run.json` (`start`):
`{sizing_rel, all_of_pm_ask}`, the run's binding and flag, never a requirement. `bind` seeds the
bound sizing's register with the PM's words (`pm_verbatims`, else a PM-verbatim intent; none for a
relayed run, whose session turns the sizing assembler already seeded as open rows) and the raw ask (`ask`, or `relayed` when an EM relayed it: never the PM's words), one row each, and drains `revisions.jsonl` -- the transport for a revision sent before a
raw ask's sizing exists -- into rows. Once bound, `workflow.revise` appends its row straight onto
the register. A row's `anchor` carries its origin (`pm_verbatims`, `ask`, `revision@<UTC>`); row
order is arrival order. `requirements.md` beside run.json is the view every stage prompt reads,
rewritten on each write. Register writes go through `locked_rmw` and the sizing schema. File I/O
only: no git, no subprocess, so the op holds the 500ms bar (a hunk-scoped `add_writes` entry reads one `git diff`).

`judge` is the one pass rule. The run's final checker applies it in its prompt and
`dispatch.land_run` re-applies it against the live register, so a revision that lands after
the check, or a verdict that skips a row, cannot reach the product commit. It is a gate beside the
delivery verifier, the terminal judge and the falsifier, never a stand-in for any of them.
`apply_verdict` writes the passed verdict back onto the rows once the commit has landed.
"""

from __future__ import annotations

import dataclasses
import hashlib
import itertools
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable, Collection, Iterable, Iterator, Mapping, Optional, Sequence

from coordinator_core.frontmatter.yaml_load import safe_load as _yaml_safe_load
from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.locked_write import MutateAbort
from coordinator_core.ops import method_step, requirement_register as rr
from coordinator_core.ops._path_guard import contained_path, safe_id
from coordinator_core.ops.dispatch_emit.ask_contract import (
    ASK_SOURCE_RELAYED,
    BASE_REF_FILE,
    CLAIM_PARAM,
    EMPTY_REGISTER_REASON,
    LATE_ROWS_FIELD,
    OP_LATE_ROWS,
    PLAN_ROW_ANCHOR_PREFIX,
    RECORD_DIR_ROOT,
    STOP_AFTER_FILE,
    STOP_AFTER_PLAN,
    empty_register_refusal,
    record_dir,
    stamp_run_stage,
)
from coordinator_core.ops.dispatch_emit import bug_close, external_original, review_floor, run_token
from coordinator_core.ops.dispatch_emit.ask_fanout_contract import slice_ask_source
from coordinator_core.ops.dispatch_emit.ledger_test_freshness import _parse_aware, stale_tests_refusal
from coordinator_core.ops.dispatch_emit.prompt_pointer import strip_glued_pointers
from coordinator_core.ops.dispatch_emit.request_validation import Field, validate_params
from coordinator_core.ops.corpus_fallback import fallback_refusal
from coordinator_core.ops.sizing_intake_contract import EM_CONTEXT_MARKER, read_em_brief, read_em_context_paths
from coordinator_core.rulings.citations import FULL_TEXT_PREFIX
from coordinator_core.session.declared_writes import declare_write

GENERATES = []

_log = logging.getLogger(__name__)

RUN_FILE = "run.json"
#: run.json key naming the box that created the record; absent when unknown.
BOX_FIELD = "box_id"
INBOX_FILE = "revisions.jsonl"
NOTES_FILE = "notes.jsonl"
#: Per-run `{nodeid, owner_run_id, reason, at}` lines: failing tests another run owns; recorded only, no landing gate reads it yet.
OWNED_RED_FILE = "owned_red.jsonl"
#: run.json key naming the halted run a fresh fire resumed.
RESUMED_FROM_FIELD = "resumed_from"
#: run.json key, true on a run whose fresh emit carried the step that records a falsifier before the work. Absent on
#: a run emitted by an engine without it, so its close owes no record. Read over the lineage.
FALSIFIER_STEP_FIELD = "falsifier_step"
#: run.json key naming the ask run a chained hop continues.
CHAIN_PARENT_FIELD = "chain_parent"
#: run.json key a chain parent records for the newest run that continues it, so a revise on the
#: ask run reaches the warp run.
CONTINUED_BY_FIELD = "continued_by"
#: run.json key naming the walled or halted run a fresh id was minted to replace.
SUPERSEDES_FIELD = "supersedes"
#: run.json key a parent records, at the child's `start`, listing the runs that resumed or superseded it: the forward
#: pointer descendant readers follow instead of scanning every run dir.
SUCCESSORS_FIELD = "successor_runs"
#: run.json key: the backend family the submitting EM authenticated (else its resolved worker backend); a chained or
#: successor run reads it from the record, never from host env.
EM_FAMILY_FIELD = "em_family"
VERIFIED_EM_ROUTE = "verified_em_route"
#: run.json key naming the halted run a minted successor inherited from (`halt_refire.PREDECESSOR_FIELD`).
PREDECESSOR_FIELD = "predecessor"
#: run.json key: UTC second of the last explicit set of `all_of_pm_ask` (revise or emit flag); the
#: latest one across a run's lineage is the value every run in it reads.
ALL_OF_AT_FIELD = "all_of_pm_ask_at"
#: run.json keys: the bound sizing's `run_token.sizing_stamp` at bind time, and the repo-relative
#: sizings the run was bound to or offered earlier, for the sizing agent to check for validity.
#: No engine reader yet: the sizing agent's validity check is the intended consumer (speculative).
SIZING_STAMP_FIELD = "sizing_stamp"
EARLIER_SIZINGS_FIELD = "earlier_sizings"
REGISTER_BASELINE_FIELD = "register_baseline"
#: Most lineage hops (`resumed_from`, `chain_parent`, `supersedes`) `carried_notes` follows.
CARRIED_HOP_CAP = 16
LEDGER_VIEW_FILE = "requirements.md"
ORIGIN_PM_VERBATIMS, ORIGIN_ASK, ORIGIN_REVISION = "pm_verbatims", "ask", "revision"
ORIGIN_RELAYED = "relayed"
#: A sender-attributed requirement a peer or EM sent through `workflow.revise` `requirement`: binding on
#: the run, never the PM's words, so it stays out of `PM_SOURCED_ORIGINS`.
ORIGIN_REQUIREMENT = "requirement"
#: Prefix of the `ruling.ref` a `workflow.revise` out_of_scope stamps: `<REVISE_REF>:<run_id>:<OUT_OF_SCOPE_REF>`.
#: Rulings written before the ruling stopped minting a row end in a revision row id instead.
REVISE_REF = "workflow.revise"
OUT_OF_SCOPE_REF = "out_of_scope"
STATUSES = ("met", "not_met", "drifted", "superseded", "post_commit", "departed", "deferred")
#: Verdict-item key carrying why a `departed` row was deliberately not done; blank or absent fails.
DEPARTURE_REASON_KEY = "departure_reason"
OWED_POST_LANDING_REASON = "owed-post-landing"
#: Verdict-item keys of a `deferred` row: who deferred it, why, and the run ids it waits on; each is required.
DEFERRER_KEY = "deferred_by"
DEFERRAL_REASON_KEY = "deferral_reason"
BLOCKING_RUNS_KEY = "blocking_run_ids"
#: Head of the `ruling.ref` a `deferred` verdict writes: `<DEFERRED_REF>:<deferrer>:<run id>,<run id>...`.
#: The ruling schema has no deferrer or run-id field, so the ref carries them; `ruling.quote` is the reason.
DEFERRED_REF = "ledger.deferred"
#: Verdict-item key naming the evidence a `met` row stands on, beside `met_by`.
EVIDENCE_KEY = "evidence"
#: Origins whose words are the PM's (or a relay/revision of them): a `met` there needs evidence.
PM_SOURCED_ORIGINS = (ORIGIN_PM_VERBATIMS, ORIGIN_RELAYED, ORIGIN_ASK, ORIGIN_REVISION)
#: Acts the terminal commit's landing performs itself: the run's consumed baton archived and the
#: plan stamped implemented, and each bug row the spine says to close closed with the landing sha.
LIFECYCLE_ACTS: tuple[str, ...] = ("baton_archive", "plan_implemented", bug_close.ACT)
#: invariant: absent from CLOSE_DISCHARGED_ACTS, so the landing never discharges it.
PUBLISHED_CHECK_ACT = "published_check"
#: Acts that can only exist after the terminal commit; a `post_commit` item names which remain.
INSTALLED_BUILD_PROOF_ACT = "installed_build_proof"
#: An untrack row's removal from the index, settled by the landing's `git ls-files` evidence.
INDEX_UNTRACK_ACT = "index_untrack"
POST_COMMIT_ACTS = (
    "commit", "sha_reply", "sha_memo", *LIFECYCLE_ACTS, PUBLISHED_CHECK_ACT, INSTALLED_BUILD_PROOF_ACT,
    INDEX_UNTRACK_ACT,
)
#: The post-commit acts the landing performs with no further sender.
CLOSE_DISCHARGED_ACTS: tuple[str, ...] = ("commit", *LIFECYCLE_ACTS, INDEX_UNTRACK_ACT)
VERBATIM_BYTE_CAP = 16 * 1024
#: Most bytes the requirements view holds, and most bytes all ask records of one run load together.
LEDGER_VIEW_MAX_BYTES = 12288
ASK_LOAD_MAX_BYTES = 24576
_WHOLE_ASK_FILES = ("ask.md", "relayed-ask.md", "pm-intent.md")
_SHORT_FIRST_CHARS = 200
_CUT_FIRST_CHARS = 80
#: Every seeded row's surface: a PM sentence names no entry kind, so the checker judges `wired`
#: as reachable from the product at all.
ROW_SURFACE = "internal"
#: Item origin of a register row minted from a plan row (anchor `plan-row:<id>`).
ORIGIN_PLAN_ROW = "plan-row"
NOT_A_ROW_REASON = "names no requirement row"
NOTE_NOT_MET_REASON = "revise note not met"
UNJUDGED_REASON = "unjudged (arrived after the check, or skipped)"
#: Failure reason (with `judgeable: True`) for an omitted row that arrived before the reopen-closed marker:
#: the run can still reopen verify for it, so the commit gate refuses it typed instead of as unjudged.
JUDGEABLE_REASON = "judgeable: arrived before the final read; the run reopens verify for it"
#: Reply key of `workflow.late_rows` listing served register ids whose serving rows produced no change.
REWORK_ROWS_FIELD = "rework_rows"
#: An `open` row key and reason for a live revise note the verdict did not judge: EM context, carried
#: to the delivery record, never a failure.
LATE_NOTE_KEY = "late_note"
NOTE_ADVISORY_KEY = "note_advisory"
LATE_NOTE_REASON = "arrived after the check: carried open, not judged"

_PARAMS = (
    Field("run_id", "nonempty_str", required=True),
    Field("verbatim", "str"),
    Field("requirement", "str"),
    Field("note", "str"),
    Field("revision_kind", "str"),
    Field("all_of_pm_ask", "bool"),
    Field("out_of_scope", "str_list"),
    Field("post_landing", "str_list"),
    Field("withhold_paths", "list"),
    Field("release_withhold", "list"),
    Field("accept_partial", "list"),
    Field("park_rows", "list"),
    Field("reopen", "nonempty_str"),
    Field("add_paths", "list"),
    Field("add_writes", "list"),
    Field("test_targets", "list"),
    Field("widen_row", "list"),
    Field("widened", "list"),
    Field("unwiden", "list"),
    Field("move_widened", "dict"),
    Field("credit_chunks", "list"),
    Field("order_rows", "list"),
    Field("owned_red", "list"),
    Field("pre_existing", "list"),
    Field("retract_note", "dict"),
    Field("retract_row", "dict"),
    Field("build_only", "bool"),
    Field("bind_plan", "str"),
    Field("stop_after", "str"),
    Field("base_ref", "str"),
    Field("exit_criterion", "str"),
    Field("from", "str"),
    Field("origin", "str"),
    Field("turn", "dict"),
    Field("protest_pm_verbatim", "dict"),
    Field(CLAIM_PARAM, "bool"),
    Field("halted", "dict"),
    Field("inline_review", "dict"),
    Field("ledger_verdict", "dict"),
    Field("objective_loop", "dict"),
)
# invariant: `unwiden` removes only a W<n> row whose body starts with this marker, the one `_widen_footprint` writes.
ENGINE_WIDEN_MARKER = "Engine-written by workflow.revise on run "
_ENGINE_ROW_ID = re.compile(r"W[0-9]+")
#: `workflow.revise` `origin` value: the verbatim is the PM's own words, cited by `turn`.
PM_ORIGIN_PARAM = "pm"
#: Separator between a revision anchor's UTC stamp and the peer session that sent it.
SENDER_SEP = " from "
_SIZING_SCHEMA = Path(__file__).resolve().parents[2] / "frontmatter" / "schemas" / "sizing-object.schema.json"


class LedgerRefused(ValueError):
    """The run or the revision cannot be admitted; the message names the cause. `code` is the typed refusal code, when one is declared."""

    code: Optional[str] = None


HANDOVER_PENDING_STATUS = "handover_pending"
#: Longest a held mint is told to wait before retrying.
HANDOVER_RETRY_CAP_SECS = 30


class HandoverPending(Exception):
    """A publish handover is pending: the mint is held, not refused. `reply` is
    `{status: handover_pending, retry_after: <secs>}`; nothing was written."""

    def __init__(self, remaining_secs: float) -> None:
        self.retry_after = max(1, min(HANDOVER_RETRY_CAP_SECS, int(remaining_secs) + 1))
        self.reply = {"status": HANDOVER_PENDING_STATUS, "retry_after": self.retry_after}
        super().__init__(f"{HANDOVER_PENDING_STATUS}: retry after {self.retry_after}s")


SANDBOX_DISCHARGE_REASON_PREFIX = "sandbox-discharge: "


@dataclass(frozen=True)
class Item:
    id: str
    text: str
    origin: str
    at: str
    anchor: str = ""
    sender: str = ""
    sandbox_discharge: str = ""  # a `rr.SANDBOX_DISCHARGE_KINDS` member, or "" when unclassified

    def to_json(self) -> dict:
        out = {"id": self.id, "text": self.text, "origin": self.origin, "at": self.at}
        if self.sender:
            out["from"] = self.sender
        return out


@dataclass(frozen=True)
class Ledger:
    """The rows a run is judged against, including original obligations with unverified rulings.
    `withheld` (`{id, reason}`) are the rows a `workflow.revise` ruled out of scope: not judged,
    always carried open.

    invariant: `post_landing` ids are never written met and a `not_met` one still fails the judge; only `ledger.post_serve_verdict` does that."""

    items: tuple[Item, ...]
    all_of_pm_ask: bool
    sizing_rel: Optional[str] = None
    withheld: tuple[dict, ...] = ()
    unauthenticated_dispositions: tuple[str, ...] = ()
    run_id: Optional[str] = None
    post_landing: tuple[str, ...] = ()

    def to_json(self) -> dict:
        return {"items": [i.to_json() for i in self.items], "all_of_pm_ask": self.all_of_pm_ask}


def run_dir(repo_root: Path, run_id: str) -> Path:
    """The run's record directory (`ask_contract.record_dir`); LedgerRefused on an unsafe id or an escape."""
    try:
        return record_dir(Path(repo_root), run_id)
    except ValueError as exc:
        raise LedgerRefused(str(exc)) from exc


def _parent_lists_run(root: Path, run_id: str) -> bool:
    """True when some write-once parent record under scratch/warp lists `run_id` among its minted runs."""
    from coordinator_core.ops.dispatch_emit.ask_fanout_contract import ParentRecord, parent_record_rel

    for path in root.glob(parent_record_rel("*")):
        try:
            record = ParentRecord.from_json(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if any(r.run_id == run_id for r in record.runs):
            return True
    return False


def _run_is_minted(root: Path, run_id: str) -> bool:
    """True when the engine minted `run_id`: a run token record, a defer-params spill naming it, or a
    parent record listing it. Cheapest witness first; the parent-record glob last."""
    if run_token.minted_at(root, run_id) is not None:
        return True
    try:
        if _recorded_emit_params(root, run_id) is not None:
            return True
    except LedgerRefused:
        pass
    if _halted_record_witness(root, run_id) or _emit_receipt_witness(root, run_id):
        return True
    if _run_manifest_witness(root, run_id):
        return True
    return _parent_lists_run(root, run_id)


def _run_manifest_witness(root: Path, run_id: str) -> bool:
    """True when the run's own record directory holds an engine-staged `manifest.json` whose `run_dir` names
    that run: a warp run halted or dead before any token, spill, parent record or `halted.json` still carries
    its manifest. A manifest naming another run, or an unreadable one, is no witness."""
    try:
        base = run_dir(root, run_id)
        data = json.loads((base / "manifest.json").read_text(encoding="utf-8"))
    except (LedgerRefused, OSError, ValueError):
        return False
    named = data.get("run_dir") if isinstance(data, dict) else None
    if not isinstance(named, str):
        return False
    return named.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1] == run_id


def _emit_receipt_witness(root: Path, run_id: str) -> bool:
    """True when the run's record directory holds an emission receipt (`*.workflow.mjs.emitted.json`) whose
    `session_id` is the calling session: a `--only-incomplete` emit mints no token, spill or parent record,
    and only its emitting owner may revise it. An unidentified caller or a foreign receipt is not a witness."""
    from coordinator_core.group_em import read_pass

    caller = read_pass.caller_session_id()
    if not caller:
        return False
    try:
        base = run_dir(root, run_id)
        receipts = sorted(base.glob("*.workflow.mjs.emitted.json"))
    except (LedgerRefused, OSError):
        return False
    for path in receipts:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("session_id") == caller and isinstance(data.get("sha256"), str):
            return True
    return False


def _halted_record_witness(root: Path, run_id: str) -> bool:
    """True when the run's own record directory holds an engine-written `halted.json` (an over-cap halt
    leaves no token, spill or parent record). A post-land tripwire marker is no witness: `reopen_red` writes
    it for any run id it is handed."""
    from coordinator_core.ops.dispatch_emit import halted_run

    try:
        marker = halted_run.read_strict(run_dir(root, run_id))
    except (LedgerRefused, ValueError):
        return False
    return bool(marker) and marker.get("status") == halted_run.STATUS_HALTED and (
        marker.get("halted") != halted_run.HALT_POST_LAND_TRIPWIRE_RED
    )


def _blitz_run_paths(root: Path, run_id: str) -> tuple[Optional[Path], Optional[str]]:
    """``(script path, revisions rel)`` of an emitted bug-blitz run, or ``(None, None)`` (unsafe id or no script)."""
    from coordinator_core.bug_blitz.contract import blitz_revisions_rel, blitz_script_rel

    try:
        script = Path(root) / blitz_script_rel(run_id)
        revisions = blitz_revisions_rel(run_id)
    except ValueError:
        return None, None
    return (script, revisions) if script.is_file() else (None, None)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_design(anchor: object) -> bool:
    """Is this a design-conformance row (anchor carries `design_conformance.ANCHOR_PREFIX`)?"""
    from coordinator_core.ops.dispatch_emit.design_conformance import ANCHOR_PREFIX

    return isinstance(anchor, str) and anchor.startswith(ANCHOR_PREFIX)


def _design_failure(
    item: Item, row: Mapping, repo_root: Optional[Path], plan_text: Optional[str],
    wave_reviews: Sequence[Mapping] = (), noted_paths: Sequence[str] = (),
) -> Optional[str]:
    """Why a `met` design row fails: evidence_refusal's sentence, else None."""
    from coordinator_core.ops.dispatch_emit.design_conformance import evidence_refusal

    if repo_root is None:
        return f"design row {item.id}: no repo root to check its evidence against"
    return evidence_refusal(
        Path(repo_root),
        {rr.ROW_ID: item.id, rr.ROW_ANCHOR: item.anchor, rr.ROW_TEXT: item.text},
        row, plan_text, wave_reviews=wave_reviews, noted_paths=noted_paths,
    )


def _origin(anchor: object) -> tuple[str, str]:
    """(origin, at) from a row anchor; a row from a source document has origin ''."""
    text = method_step.split_anchor(anchor if isinstance(anchor, str) else "")[0]
    if text.startswith(ORIGIN_REVISION + "@"):
        return ORIGIN_REVISION, text[len(ORIGIN_REVISION) + 1:].partition(SENDER_SEP)[0]
    if text.startswith(ORIGIN_REQUIREMENT + "@"):
        return ORIGIN_REQUIREMENT, text[len(ORIGIN_REQUIREMENT) + 1:].partition(SENDER_SEP)[0]
    if text in (ORIGIN_PM_VERBATIMS, ORIGIN_ASK, ORIGIN_RELAYED):
        return text, ""
    if re.fullmatch(ORIGIN_PM_VERBATIMS + r" turn [0-9]+", text):
        return ORIGIN_PM_VERBATIMS, ""
    if text.startswith(PLAN_ROW_ANCHOR_PREFIX):
        return ORIGIN_PLAN_ROW, text[len(PLAN_ROW_ANCHOR_PREFIX):]
    return "", ""


def _sender(anchor: object) -> str:
    """The peer session a revision anchor names, else '' (an EM revision carries none)."""
    text = anchor if isinstance(anchor, str) else ""
    named = text.startswith((ORIGIN_REVISION + "@", ORIGIN_REQUIREMENT + "@"))
    return text.partition(SENDER_SEP)[2].strip() if named else ""


def _clean_sender(sender: object) -> str:
    return " ".join(sender.split()) if isinstance(sender, str) else ""


def _revision_anchor(at: str, sender: object) -> str:
    who = _clean_sender(sender)
    return f"{ORIGIN_REVISION}@{at}" + (SENDER_SEP + who if who else "")


def _requirement_anchor(at: str, sender: object) -> str:
    """`requirement@<at> from <sender>`; the sender is mandatory (it is the row's only attribution)."""
    who = _clean_sender(sender)
    if not who:
        raise LedgerRefused("requirement needs a non-blank `from`: the sender is the row's attribution")
    return f"{ORIGIN_REQUIREMENT}@{at}{SENDER_SEP}{who}"


#: `retract_row` key: the EM drops any row not in `GARBAGE_PROTECTED_ORIGINS` (a revision row, engine- or
#: EM-written: origin is the only discriminator the engine holds), of any status or claim, with no PM verbatim.
GARBAGE_KEY = "engine_garbage"
#: Origins `engine_garbage` never drops: the PM's words, the raw ask and its relay.
GARBAGE_PROTECTED_ORIGINS = (ORIGIN_PM_VERBATIMS, ORIGIN_ASK, ORIGIN_RELAYED)
RETRACTABLE_ORIGINS = (ORIGIN_REVISION, ORIGIN_RELAYED, ORIGIN_REQUIREMENT)
_ERROR_CODE_RE = re.compile(r'"code"\s*:\s*(-32\d{3})')


def error_envelope_code(text: str) -> Optional[int]:
    """The JSON-RPC error code when `text` is an error envelope (a JSON object whose `error` holds an
    integer `code`, with or without a `"jsonrpc"` marker; or text embedding a `"jsonrpc"` object with `"error"`
    and a `-32xxx` code), else None."""
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict) and isinstance(err.get("code"), int) and not isinstance(err.get("code"), bool):
            return err["code"]
        return None
    if '"jsonrpc"' in text and re.search(r'"error"\s*:\s*\{', text):
        found = _ERROR_CODE_RE.search(text)
        if found:
            return int(found.group(1))
    return None


RULING_ID_RE = re.compile(r"\bJ\d+\b")


def pending_ruling_ids(rows: Sequence[Mapping]) -> tuple[str, ...]:
    """J<n> ids named by still-open (open/partial) revision rows, in row then text order, deduped."""
    seen: dict[str, None] = {}
    for row in rows:
        if _origin(row.get(rr.ROW_ANCHOR))[0] not in (ORIGIN_REVISION, ORIGIN_REQUIREMENT):
            continue
        if row.get(rr.ROW_STATUS) not in (rr.STATUS_OPEN, rr.STATUS_PARTIAL):
            continue
        text = row.get(rr.ROW_TEXT)
        for found in RULING_ID_RE.findall(text if isinstance(text, str) else ""):
            seen.setdefault(found)
    return tuple(seen)


def read_run(dir_: Path) -> Optional[dict]:
    """run.json, or None when the run was emitted without a ledger."""
    try:
        data = json.loads((Path(dir_) / RUN_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_run(dir_: Path, data: dict, *, was: Optional[str] = None) -> None:
    """Write run.json and mirror its `sizing_rel` into the bound-run index (`halted_run.bound_runs`); `was` is the
    sizing a rebind moved the run off."""
    from coordinator_core.locked_write import held_lock

    with held_lock(dir_ / RUN_FILE, timeout=0.1):
        prior = read_run(dir_) or {}
        latest = verified_route(prior)
        candidate = verified_route(data)
        if latest is not None and candidate is not None and latest != candidate:
            raise RoutingUnresolved(f"Run {dir_.name} is already bound to a different authenticated EM route.")
        route = latest or candidate
        if route is not None:
            data = {**data, VERIFIED_EM_ROUTE: route, EM_FAMILY_FIELD: route["provider"]}
        if "request_generation" in prior:
            data = {**data, "request_generation": prior["request_generation"]}
        _replace_run(dir_, data, was=was)


def _with_box(dir_: Path, data: dict) -> dict:
    """`data` with `BOX_FIELD` settled against the record on disk. A folder that already holds a halt marker
    or a manifest may have been made on another box, so it is never named."""
    from coordinator_core.ops.dispatch_emit import halted_run

    out = {key: value for key, value in data.items() if key != BOX_FIELD}
    path = dir_ / RUN_FILE
    if path.exists():
        prior = read_run(dir_) or {}
        if BOX_FIELD in prior:
            out[BOX_FIELD] = prior[BOX_FIELD]
    elif not any((dir_ / name).exists() for name in (halted_run.HALTED_FILE, "manifest.json")):
        box = halted_run._writer_box()
        if box is None:
            _log.warning("no box identity; %s is written without %s", path, BOX_FIELD)
        else:
            out[BOX_FIELD] = box
    return out


def _replace_run(dir_: Path, data: dict, *, was: Optional[str] = None) -> None:
    """Replace run.json while holding its write lock. `BOX_FIELD` is set only when the record is created
    and is carried from disk afterwards, whatever `data` holds."""
    from coordinator_core.atomic_replace import atomic_write_bytes
    from coordinator_core.ops.dispatch_emit import halted_run

    Path(dir_).mkdir(parents=True, exist_ok=True)
    data = _with_box(Path(dir_), data)
    atomic_write_bytes(
        Path(dir_) / RUN_FILE, (json.dumps(data, sort_keys=True) + "\n").encode("utf-8"), preserve_mode=False
    )
    halted_run.track_run_binding(Path(dir_), data.get("sizing_rel"), was=was, earlier=data.get(EARLIER_SIZINGS_FIELD))
    _index_sizing(Path(dir_), data.get("sizing_rel"))


def _index_sizing(dir_: Path, sizing_rel: object) -> None:
    """Record the run's sizing in the halted-run index; a layout that is not a record dir records nothing."""
    from coordinator_core.ops.dispatch_emit import halted_run, halted_withheld_index

    root = halted_run._root_of(dir_)
    sig = None if root is None else halted_withheld_index.sizing_sig(os.path.join(dir_, RUN_FILE))
    if sig is not None:
        halted_withheld_index.record_sizings(
            root, [(dir_.name, sig, sizing_rel if isinstance(sizing_rel, str) else "")]
        )


def _inbox(dir_: Path) -> list[dict]:
    try:
        raw = (Path(dir_) / INBOX_FILE).read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    out = []
    for line in raw.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue  # a torn tail line from a crashed writer; the rest stands
        if isinstance(entry, dict) and isinstance(entry.get("text"), str) and entry["text"].strip():
            out.append(entry)
    return out


def carry_inbox(repo_root: Path, from_run_ids: Iterable[str], to_run_id: str) -> int:
    """Append the queued revisions filed under `from_run_ids` that `to_run_id`'s inbox lacks (matched on
    stripped text); the count appended. Unsafe ids and missing dirs carry nothing."""
    return len(carry_inbox_entries(repo_root, from_run_ids, to_run_id))


def carry_inbox_entries(repo_root: Path, from_run_ids: Iterable[str], to_run_id: str) -> list[dict]:
    """`carry_inbox`, answering the appended entries (`{text, at, from?}`, `source` added) so a caller can name them."""
    from coordinator_core.atomic_append import append_line

    try:
        dest = run_dir(repo_root, to_run_id)
    except LedgerRefused:
        return []
    if not dest.is_dir():
        return []
    have = {e["text"].strip() for e in _inbox(dest)}
    carried: list[dict] = []
    for source_id in from_run_ids:
        if source_id == to_run_id:
            continue
        try:
            source = run_dir(repo_root, source_id)
        except LedgerRefused:
            continue
        for entry in _inbox(source):
            key = entry["text"].strip()
            if key in have:
                continue
            append_line(dest / INBOX_FILE, (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8"))
            have.add(key)
            carried.append({**entry, "source": source_id})
    if carried:
        declare_write(dest / INBOX_FILE)
    return carried


def carry_notes(repo_root: Path, from_run_ids: Iterable[str], to_run_id: str, *, link: bool = True) -> list[dict]:
    """Copy the live notes of each `from_run_ids` run (its `resumed_from` chain included) that
    `to_run_id`'s own chain lacks (matched on (note, at)) into `to_run_id`'s `NOTES_FILE`, then refresh
    its requirements view; the notes copied, each with `run` naming its source. Unsafe ids and missing
    dirs carry nothing. `link=False` writes no successor pointer onto any source run."""
    from coordinator_core.atomic_append import append_line
    from coordinator_core.ops.dispatch_emit import run_notes

    try:
        dest = run_dir(repo_root, to_run_id)
    except LedgerRefused:
        return []
    if not dest.is_dir():
        return []
    have = {(e["note"], e["at"]) for e in carried_notes(repo_root, to_run_id)}
    moved: list[dict] = []
    for source_id in from_run_ids:
        if source_id == to_run_id:
            continue
        try:
            run_dir(repo_root, source_id)
        except LedgerRefused:
            continue
        for e in run_notes.live(carried_notes(repo_root, source_id)):
            key = (e["note"], e["at"])
            if key in have:
                continue
            origin_run = e.get("origin_run") or e["run"]
            origin_id = e.get("origin_id") or e["id"]
            line = json.dumps(
                {"note": e["note"], "at": e["at"], "origin_run": origin_run, "origin_id": origin_id},
                ensure_ascii=False,
            ) + "\n"
            append_line(dest / NOTES_FILE, line.encode("utf-8"))
            have.add(key)
            moved.append({**e, "run": source_id, "origin_run": origin_run, "origin_id": origin_id})
    if moved:
        declare_write(dest / NOTES_FILE)
        for source_id in dict.fromkeys(e["run"] for e in moved) if link else ():
            _record_successor(repo_root, source_id, to_run_id)
        _write_view(repo_root, dest, to_run_id)
    return moved


def read_notes(dir_: Path) -> list[str]:
    """The `note` strings of the run's `NOTES_FILE` not retracted, oldest first; malformed lines and
    non-string notes are skipped, a missing file yields []. A retracted note names no path to
    `noted_paths`."""
    from coordinator_core.ops.dispatch_emit import run_notes

    return [e["note"] for e in run_notes.live(run_notes.entries(Path(dir_) / NOTES_FILE, ""))]


def note_ids(dir_: Path) -> list[str]:
    """The ids (`N<k>`) of the run's live revise notes, oldest first; the checker judges a note
    under its id although a note is never a register row."""
    from coordinator_core.ops.dispatch_emit import run_notes

    return [e["id"] for e in run_notes.live(run_notes.entries(Path(dir_) / NOTES_FILE, ""))]


def noted_paths(repo_root: Path, dir_: Path) -> list[str]:
    """Repo-relative, forward-slash paths of the files the run's stored notes name, first-seen order."""
    return _paths_named(repo_root, read_notes(dir_))


def path_tokens(text: str) -> list[str]:
    """The whitespace-split tokens of `text` with wrapping quotes, brackets and trailing
    punctuation stripped; candidates only, none checked against disk."""
    out = []
    for token in text.split():
        out.append(token.strip("`'\"[]<>(").rstrip(".,;:)").strip("`'\"[]<>("))
    return out


class _TrackedIndex:
    """The tracked path set, read from the git index at most once and only on first use; an unreadable
    index is the empty set."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._paths: Optional[frozenset] = None

    def paths(self) -> frozenset:
        if self._paths is None:
            from coordinator_core.git.git_state import read_index_paths

            try:
                self._paths = frozenset(read_index_paths(self._root))
            except (OSError, ValueError):  # IndexParseError is a ValueError; no index, no suffix resolution
                self._paths = frozenset()
        return self._paths


def _resolve_in_tree(
    root: Path, token: str, tracked: "_TrackedIndex", *, new_file: bool = False,
) -> Optional[str]:
    """The one repo-relative file `token` names: the exact root-relative file, else the single tracked path
    ending in `/<token>`; None for an ambiguous, unmatched or non-path-shaped token, never a guessed root path.
    With `new_file`, a token no tracked path matches by suffix still resolves to itself when its parent
    directory holds tracked files at the root (a file the run will create); an ambiguous token never does."""
    from coordinator_core.ops.dispatch_emit.design_conformance import _contained_file

    tok = token.strip().replace("\\", "/").removeprefix("./")
    if not tok:
        return None
    found = _contained_file(root, tok)
    if found is not None:
        return found.relative_to(root).as_posix()
    if tok.startswith("/") or ".." in tok.split("/") or not ("/" in tok or "." in tok):
        return None
    if tok in tracked.paths():
        return tok
    hits = [p for p in tracked.paths() if p.endswith("/" + tok)]
    if len(hits) == 1:
        return hits[0]
    parent = tok.rpartition("/")[0]
    if new_file and not hits and parent and any(p.startswith(parent + "/") for p in tracked.paths()):
        return tok
    return None


def _paths_named(
    repo_root: Path, notes: Iterable[str], *, tracked: Optional["_TrackedIndex"] = None,
) -> list[str]:
    """Repo files the notes name; a token with no word character ("-", "...") is never a path. With `tracked`,
    a token that is not an existing root-relative file also resolves by a unique tracked-path suffix."""
    from coordinator_core.ops.dispatch_emit.design_conformance import _contained_file

    root = Path(repo_root).resolve()
    out: list[str] = []
    for note in notes:
        for token in path_tokens(note):
            if not any(ch.isalnum() or ch == "_" for ch in token):
                continue
            if tracked is not None:
                rel = _resolve_in_tree(root, token, tracked)
            else:
                found = _contained_file(root, token)
                rel = None if found is None else found.relative_to(root).as_posix()
            if rel is not None and rel not in out:
                out.append(rel)
    return out


def run_footprint(repo_root: Path, dir_: Path, sizing_rel: Optional[str]) -> Optional[tuple[set[str], list[str]]]:
    """`(files, dirs)` a staged run may write: its manifest rows' `writes` and `writes_under`, its
    `doc_writes`, and the bound sizing's `writes`. None while the run has no manifest (nothing is
    frozen yet, so no declared write can fall outside it)."""
    try:
        manifest = json.loads((Path(dir_) / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(manifest, dict):
        return None
    from coordinator_core.ops.dispatch_emit import in_run_widen

    files: set[str] = {w for w in manifest.get("doc_writes") or [] if isinstance(w, str)}
    dirs: list[str] = []
    for row in in_run_widen.live_manifest_rows(dir_, manifest.get("rows") or []):
        if isinstance(row, dict):
            files.update(w for w in row.get("writes") or [] if isinstance(w, str))
            dirs.extend(d.rstrip("/") for d in row.get("writes_under") or [] if isinstance(d, str))
    files.update(_sizing_writes(repo_root, sizing_rel))
    plan_files, plan_dirs = _plan_row_writes(repo_root, sizing_rel)
    files.update(plan_files)
    dirs.extend(plan_dirs)
    return files, dirs


def _plan_row_writes(repo_root: Path, sizing_rel: Optional[str]) -> tuple[set[str], list[str]]:
    """`(writes, writes_under)` of the task rows in the plan the sizing's `plan:` edge names, so a
    `plan.tasks.mutate add-task` row widens the footprint; empty when there is no readable plan or
    spine. One file read, no git."""
    plan = _sizing_plan(Path(repo_root), sizing_rel)[1]
    if plan is None:
        return set(), []
    try:
        rows = _spine_rows(plan.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return set(), []
    files: set[str] = set()
    dirs: list[str] = []
    for row in rows if isinstance(rows, list) else ():
        if isinstance(row, dict):
            files.update(w.replace("\\", "/") for w in row.get("writes") or [] if isinstance(w, str))
            dirs.extend(
                d.replace("\\", "/").rstrip("/") for d in row.get("writes_under") or [] if isinstance(d, str)
            )
    return files, dirs


def _sizing_writes(repo_root: Path, sizing_rel: Optional[str]) -> set[str]:
    """The bound sizing's `writes` entries; empty when unbound or unreadable."""
    if not sizing_rel:
        return set()
    import yaml

    try:
        sizing = _yaml_safe_load(_sizing_path(Path(repo_root), sizing_rel).read_text(encoding="utf-8"))
    except (LedgerRefused, OSError, yaml.YAMLError):
        return set()
    return {w for w in sizing.get("writes") or [] if isinstance(w, str)} if isinstance(sizing, dict) else set()


def _widen_or_record(
    root: Path, dir_: Path, run: Optional[Mapping], run_id: str, paths: Sequence[str], why: str,
    outcome: Optional[dict],
) -> list[str]:
    """Covers `paths` through `_widen_footprint`; when no plan row can take them, records each path that is
    not edit-guarded as a run widen (`in_run_widen.record_widen`) so it is covered anyway. Returns the
    edit-guarded paths left uncovered: the only ones a caller may refuse."""
    if not paths or _widen_footprint(root, run, run_id, paths, why, outcome):
        return []
    from coordinator_core.ops.dispatch_emit import in_run_widen
    from coordinator_core.ops.dispatch_emit.edit_guarded import is_edit_guarded

    guarded = [p for p in paths if is_edit_guarded(p, root)]
    recorded = [p for p in paths if p not in guarded]
    for p in recorded:
        in_run_widen.record_widen(dir_, "revise", p)
    if recorded and outcome is not None:
        outcome.setdefault("footprint_widened", []).append({"row": "revise", "paths": recorded})
    return guarded


def _addition_route(run_id: str, paths: Sequence[str]) -> str:
    return (
        f"run {run_id}'s write set does not cover {', '.join(paths)}; workflow.revise cannot add scope or "
        "write paths. Fire a new ask naming them, or resize the sizing (add them to its `writes`) and refire."
    )


def _attribute_widened(root: Path, dir_: Path, run_id: str, outcome: Optional[dict]) -> list[str]:
    """Registers each path the run's widen record names in the run's write prints (`run_write_prints`),
    so a later write of it by the run's own agent resolves to this run and lands like a planned write.
    Only a path whose bytes are HEAD's is printed (spawn-free): a dirty or absent path carries bytes no
    record can credit to the run yet, and the landing refuses it by name when they stay unattributed.
    Returns the paths registered, also on `outcome["widened_attributed"]`; never raises."""
    try:
        from coordinator_core.ops.dispatch_emit import in_run_widen, kept_work, run_write_prints

        held = run_write_prints.read(root, run_id) or {}
        wanted = [p for p in in_run_widen.widened_paths(dir_) if p not in held]
        if not wanted:
            return []
        at_head = kept_work._head_blob_shas(root, wanted)
        clean = [p for p in wanted if p in at_head and kept_work.fingerprint(root, p) == at_head[p]]
        if clean:
            run_write_prints.record(root, run_id, clean)
            if outcome is not None:
                outcome.setdefault("widened_attributed", []).extend(clean)
        return clean
    except Exception:  # noqa: BLE001 -- attribution is advisory; the landing refuses an unattributed write
        return []


def _refuse_additions(
    root: Path, dir_: Path, run_id: str, run: Optional[Mapping], add_paths: Sequence,
    outcome: Optional[dict] = None, plan_covers_unstaged: bool = False,
) -> None:
    """Widens the plan by an engine-written row (`_widen_footprint`) for every `add_paths` entry outside
    the run's write set; LedgerRefused naming them when the sizing has no readable plan or the row is
    refused. An unstaged run's write set is its sizing's `writes` alone, plus the plan's rows when
    `plan_covers_unstaged` (a research pipeline run stages no manifest). A plain entry the write set
    already covers is listed on `outcome["add_paths_covered"]`, never dropped. A note is not checked
    here (`_note_uncovered_paths` handles it per note, never by raising)."""
    sizing_rel = run.get("sizing_rel") if run is not None and isinstance(run.get("sizing_rel"), str) else None
    declared: list[str] = []
    row_widens: list[dict] = []
    for entry in add_paths:
        raw = entry.get("path") if isinstance(entry, Mapping) else entry
        if not isinstance(raw, str) or not raw.strip():
            raise LedgerRefused("add_paths must be a list of repo-relative path strings")
        declared.append(raw.strip().replace("\\", "/").removeprefix("./"))
        row = entry.get("row") if isinstance(entry, Mapping) else None
        if isinstance(row, str) and row.strip():
            row_widens.append({"row": row.strip(), "path": declared[-1]})
    outside: list[str] = []
    if declared:
        footprint = run_footprint(root, dir_, sizing_rel)
        if footprint is not None:
            files, dirs = footprint
        elif plan_covers_unstaged:
            plan_files, dirs = _plan_row_writes(root, sizing_rel)
            files = _sizing_writes(root, sizing_rel) | plan_files
        else:
            files, dirs = _sizing_writes(root, sizing_rel), []
        outside = [p for p in dict.fromkeys(declared) if p not in files and not any(p.startswith(d + "/") for d in dirs)]
    row_paths = {w["path"] for w in row_widens}
    covered = [p for p in dict.fromkeys(declared) if p not in outside and p not in row_paths]
    if covered and outcome is not None:
        outcome["add_paths_covered"] = covered
    plain = [p for p in outside if p not in row_paths]
    refused_plain = _widen_or_record(root, dir_, run, run_id, plain, "add_paths: " + ", ".join(plain), outcome)
    if refused_plain:
        raise LedgerRefused(_addition_route(run_id, refused_plain))
    wanted_by_row: dict[str, list[str]] = {}
    for w in row_widens:
        wanted_by_row.setdefault(w["row"], []).append(w["path"])
    stamp = _stamp_for_rows(root, run, wanted_by_row) if wanted_by_row else None
    unstamped = {p for r in (stamp[2] if stamp else wanted_by_row) for p in wanted_by_row[r]}
    fallback = [p for p in outside if p in unstamped]
    refused_fallback = _widen_or_record(
        root, dir_, run, run_id, fallback, "add_paths: " + ", ".join(fallback), outcome,
    )
    if refused_fallback:
        raise LedgerRefused(_addition_route(run_id, refused_fallback))
    if stamp is not None and stamp[1] and not _apply_row_writes(root, (stamp[0], stamp[1])):
        stamped = {p for u in stamp[1] for p in wanted_by_row[u["id"]]}
        late = [p for p in outside if p in stamped]
        refused_late = _widen_or_record(root, dir_, run, run_id, late, "add_paths: " + ", ".join(late), outcome)
        if refused_late:
            raise LedgerRefused(_addition_route(run_id, refused_late))
    if row_widens:
        from coordinator_core.ops.dispatch_emit import in_run_widen

        recorded = in_run_widen.record_widens(dir_, row_widens)
        if outcome is not None and recorded:
            outcome["widened"] = outcome.get("widened", 0) + recorded


def _judge_agent_types() -> frozenset[str]:
    """Agent types that judge a row; a widened row's `author` is never one of them."""
    from coordinator_core.ops.dispatch_emit.completion_gate import JUDGE_AGENT
    from coordinator_core.ops.dispatch_emit.falsifier_integrity_phase import REVIEWER_AGENT_TYPE

    return frozenset({JUDGE_AGENT, REVIEWER_AGENT_TYPE})


_ROW_ID_TOKEN = re.compile(r"(?<![\w/.\\-])([A-Z]{1,3})(\d+)(?![\w])")


def _refuse_unhonourable_note(root: Path, run: Mapping, note: str) -> None:
    """Raises LedgerRefused `revise-note-unhonourable` when `note` names a row id the run's plan spine lacks
    (a token of a letter-prefix the spine uses, so register ids and free prose never trip it) or an explicit
    "widen to" path no widen_row can admit (absolute or escaping, not under `paths.scratch_root`). Writes nothing."""
    from coordinator_core.ops.dispatch_emit import run_add_writes

    sizing_rel = run.get("sizing_rel") if isinstance(run.get("sizing_rel"), str) else None
    spine = {str(r.get("id")) for r in _spine_view(root, sizing_rel) if isinstance(r, Mapping) and r.get("id")}
    prefixes = {m.group(1) for sid in spine for m in [re.fullmatch(r"([A-Z]{1,3})(\d+)", sid)] if m}
    absent = sorted(
        {m.group(0) for m in _ROW_ID_TOKEN.finditer(note) if m.group(1) in prefixes and m.group(0) not in spine}
    )
    escaping: list[str] = []
    for m in _WIDEN_TO.finditer(note.replace("\\", "/")):
        for token in re.split(r"[\s,]+", m.group(1).strip()):
            token = token.strip("`'\"()")
            if not token or not (run_add_writes.is_absolute(token) or ".." in token.split("/")):
                continue
            try:
                run_add_writes.validate([{"chunk": "x", "path": token, "reason": "x"}], verb="widen_row")
            except ValueError:
                escaping.append(token)
    if not (absent or escaping):
        return
    parts = []
    if absent:
        parts.append(f"rows {', '.join(absent)} are not on the run's plan spine")
    if escaping:
        parts.append(f"paths {', '.join(escaping)} cannot be admitted by any row (see paths.scratch_root)")
    refusal = LedgerRefused("revise-note-unhonourable: the note names " + "; ".join(parts) + "; nothing was written")
    refusal.code = "revise-note-unhonourable"
    raise refusal


def _admit_add_writes(
    root: Path, run_id: str, run: Optional[Mapping], add_writes: Sequence, verb: str = "add_writes",
) -> tuple[list, str]:
    """`(entries, witness)` for an `add_writes` or `widen_row` call (`verb`): every `{chunk, path, reason}`
    valid, a chunk of the run's plan spine, no path owned by another live run, and a resolvable witness
    session; `widen_row` also refuses a row whose disposition is not open or coded. Writes nothing;
    raises LedgerRefused on the first failed check."""
    from coordinator_core.ops.dispatch_emit import run_add_writes

    try:
        entries = run_add_writes.validate(add_writes, verb=verb)
    except ValueError as exc:
        raise LedgerRefused(str(exc)) from exc
    if run is None:
        raise LedgerRefused(f"{verb} needs an emitted run: a held or pipeline run has no footprint rows to widen")
    witness = run_add_writes.witness(root)
    if witness is None:
        raise LedgerRefused(f"{verb} needs a witness: no resolvable EM session")
    external = [e for e in entries if e.get("scope") == "external"]
    internal = [e for e in entries if e.get("scope") != "external"]
    judged = sorted({e["chunk"] for e in external if e.get("author") in _judge_agent_types()})
    if judged:
        raise LedgerRefused(
            f"{verb} refused: author of {', '.join(judged)} is a judge agent type; a widened row's author must be distinct from its judge"
        )
    foreign = run_add_writes.foreign_owned(root, run_id, [e["path"] for e in internal])
    if foreign:
        raise LedgerRefused(
            f"{verb} refused: " + "; ".join(f"{p} is owned by live run {r}" for p, r in foreign.items())
        )
    try:
        entries = run_add_writes.resolve_scope(root, entries)
    except ValueError as exc:
        raise LedgerRefused(str(exc)) from exc
    sizing_rel = run.get("sizing_rel") if isinstance(run.get("sizing_rel"), str) else None
    plan_present = bool(_plan_rows(root, sizing_rel))
    rows = {r.get("id"): r for r in _spine_view(root, sizing_rel) if isinstance(r, dict)}
    unknown = sorted({e["chunk"] for e in entries if e["chunk"] not in rows})
    if unknown:
        raise LedgerRefused(f"{verb} chunk {', '.join(unknown)} is not a row of the run's plan spine")
    if verb == "widen_row":
        closed = sorted({
            e["chunk"] for e in entries if str(rows[e["chunk"]].get("disposition") or "open") not in ("open", "coded")
        })
        if closed:
            raise LedgerRefused(
                f"widen_row refused: row {', '.join(closed)} is closed (disposition not open or coded); "
                "a closed row is never redispatched, so a prospective widen could never be made"
            )
    wanted: dict[str, list[str]] = {}
    for e in internal:
        wanted.setdefault(e["chunk"], []).append(e["path"])
    stamp = _stamp_for_rows(root, run, wanted) if wanted else ("", [], [])
    if stamp is None and not plan_present:
        stamp = ("", [], [])  # an XS run: no plan to stamp; the widen record carries X1's paths
    if stamp is None or stamp[2]:
        bad = sorted(wanted) if stamp is None else stamp[2]
        tail = "" if verb == "widen_row" else "; add_writes never dispatches new work, use add_paths for that"
        raise LedgerRefused(
            f"{verb} refused: the plan cannot stamp the writes of chunk "
            + ", ".join(bad)
            + " (" + "; ".join(p for c in bad for p in wanted[c]) + ")" + tail
        )
    return entries, witness


def _admit_test_targets(root: Path, run: Optional[Mapping], test_targets: Sequence) -> tuple[list[str], str]:
    """`(validated targets, witness)` for a `test_targets` call: every entry an existing repo-relative test
    path, an emitted run, a resolvable witness session. Writes nothing; raises LedgerRefused on the first failure."""
    from coordinator_core.ops.dispatch_emit import run_test_targets

    try:
        targets = run_test_targets.validate(test_targets, root)
    except ValueError as exc:
        raise LedgerRefused(str(exc)) from exc
    if run is None:
        raise LedgerRefused("test_targets needs an emitted run: a held or pipeline run has no verify to feed")
    witness = run_test_targets.witness(root)
    if witness is None:
        raise LedgerRefused("test_targets needs a witness: no resolvable EM session")
    return targets, witness


def _stamp_widened_rows(
    root: Path, dir_: Path, run_id: str, run: Optional[Mapping], widened: Sequence, outcome: Optional[dict],
) -> None:
    """Appends each well-formed `widened` `{row, path}` to that plan row's `writes`, so the refire's leg
    footprint covers a halt's proposed path. A row the plan lacks (or whose `writes` is unknown) falls back
    to `_widen_footprint` for the paths the footprint does not cover. Never raises: the handler's
    `record_widens` still records the item."""
    from coordinator_core.ops.dispatch_emit import in_run_widen

    entries = in_run_widen.well_formed_widens(list(widened))
    sizing_rel = run.get("sizing_rel") if run is not None and isinstance(run.get("sizing_rel"), str) else None
    wanted_by_row: dict[str, list[str]] = {}
    for e in entries:
        row_paths = wanted_by_row.setdefault(e["row"], [])
        if e["path"] not in row_paths:
            row_paths.append(e["path"])
    if not wanted_by_row:
        return
    stamp = _stamp_for_rows(root, run, wanted_by_row)
    pending = set(wanted_by_row) if stamp is None else set(stamp[2])
    if stamp is not None and stamp[1] and not _apply_row_writes(root, (stamp[0], stamp[1])):
        pending.update(u["id"] for u in stamp[1])
    wanted = list(dict.fromkeys(p for r in wanted_by_row if r in pending for p in wanted_by_row[r]))
    if not wanted:
        return
    footprint = run_footprint(root, dir_, sizing_rel)
    files, dirs = footprint if footprint is not None else (_sizing_writes(root, sizing_rel), [])
    uncovered = [p for p in wanted if p not in files and not any(p.startswith(d + "/") for d in dirs)]
    if uncovered:
        _widen_footprint(root, run, run_id, uncovered, "widened: " + ", ".join(uncovered), outcome)


def paths_outside_footprint(
    repo_root: Path, dir_: Path, sizing_rel: Optional[str], declared: Iterable[str]
) -> list[str]:
    """Declared write targets (repo-relative paths, never prose) that a staged run's frozen footprint
    does not cover; [] when it has no manifest."""
    footprint = run_footprint(repo_root, dir_, sizing_rel)
    if footprint is None:
        return []
    files, dirs = footprint
    return [p for p in dict.fromkeys(declared) if p not in files and not any(p.startswith(d + "/") for d in dirs)]


_WIDEN_TO = re.compile(r"\bwiden(?:s|ed|ing)?\s+(?:the\s+footprint\s+)?to\s+([^\n;]+)", re.IGNORECASE)
_FORCE_LOADED_NAMES = frozenset({"claude.md", "agents.md"})


def _is_force_loaded(path: str) -> bool:
    """True for an instruction file the harness force-loads (CLAUDE.md-class, AGENTS.md)."""
    from coordinator_core.claude_md_budget import is_claude_md_class

    return path.rpartition("/")[2].lower() in _FORCE_LOADED_NAMES or is_claude_md_class(path)


# invariant: a clause is read only up to its first negation, so "do not edit X" or "X is not a write" never widens.
_NEGATION = re.compile(r"\b(?:not|never|no|cannot|can't|doesn't|don't|isn't|neither|nor|without)\b", re.I)


def _note_uncovered_paths(root: Path, dir_: Path, run: Mapping, note: str) -> list[str]:
    """Repo-relative paths a staged run's frozen footprint does not cover that `note` (a PM verbatim, or a revise `note` for its `note_uncovered` warning only; a note never widens) asks to change:
    existing repo files named in a clause an edit verb governs (`sizing_xs_mint._EDIT_VERB` over
    `_CLAUSE_SPLIT`), plus every path after an explicit "widen to" in the note, plus, when the note has
    an edit clause and the run is halted, the uncovered `self_correction.needs_paths` of its halt.
    A file named in passing (no edit verb, no "widen to") is never wanted, and a force-loaded
    instruction file is wanted only through "widen to". [] when the run has no manifest. Writes nothing."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.sizing_xs_mint import _CLAUSE_SPLIT, _EDIT_VERB

    clauses = [kept for kept in (_NEGATION.split(c, 1)[0] for c in _CLAUSE_SPLIT.split(note)) if _EDIT_VERB.search(kept)]
    try:
        marker = halted_run.read_strict(dir_)
    except ValueError:
        marker = None
    is_halted = marker is not None and marker.get("status") == halted_run.STATUS_HALTED
    tracked = _TrackedIndex(root)
    explicit = _paths_named(root, [m.group(1) for m in _WIDEN_TO.finditer(note.replace("\\", "/"))], tracked=tracked)
    cited = _paths_named(root, clauses, tracked=tracked)
    wanted = list(dict.fromkeys([*[p for p in cited if not _is_force_loaded(p)], *explicit]))
    if is_halted and clauses:
        correction = marker.get("self_correction")
        needs = correction.get("needs_paths") if isinstance(correction, dict) else None
        for raw in needs if isinstance(needs, list) else ():
            resolved = _resolve_in_tree(root, raw, tracked, new_file=True) if isinstance(raw, str) else None
            if resolved is not None:
                wanted.append(resolved)
    sizing_rel = run.get("sizing_rel") if isinstance(run.get("sizing_rel"), str) else None
    return paths_outside_footprint(root, dir_, sizing_rel, wanted)


def _plan_rows(root: Path, sizing_rel: Optional[str]) -> list:
    """The plan-spine rows of the plan the sizing names; [] when there is no readable plan or spine."""
    plan = _sizing_plan(Path(root), sizing_rel)[1]
    if plan is None:
        return []
    import yaml

    from coordinator_core.frontmatter.body_blocks import LocateStatus, locate_fenced_block

    try:
        located = locate_fenced_block(plan.read_text(encoding="utf-8", errors="replace"))
        rows = yaml.safe_load(located.body) if located.status is LocateStatus.LOCATED else None
    except (OSError, yaml.YAMLError):
        return []
    return rows if isinstance(rows, list) else []


XS_ROW_ID = "X1"


def _spine_view(root: Path, sizing_rel: Optional[str]) -> list:
    """The rows a row-keyed verb may name: the plan spine, else (a readable sizing with no `plan:` edge, an XS
    run) the one synthetic row `X1` over the sizing's `writes`. Validation only: a plan-mutating caller keeps
    `_plan_rows`, since an XS run has no plan file to stamp."""
    rows = _plan_rows(root, sizing_rel)
    if rows or not sizing_rel:
        return rows
    import yaml

    try:
        sizing = _yaml_safe_load(_sizing_path(Path(root), sizing_rel).read_text(encoding="utf-8"))
    except (LedgerRefused, OSError, yaml.YAMLError):
        return rows
    if not isinstance(sizing, dict) or sizing.get("plan"):
        return rows
    return [{"id": XS_ROW_ID, "disposition": "open", "writes": sorted(_sizing_writes(root, sizing_rel))}]


def _stamp_for_rows(
    root: Path, run: Optional[Mapping], wanted_by_row: Mapping[str, Sequence[str]]
) -> Optional[tuple[str, list, list[str]]]:
    """Reads, never writes, what appending each row's paths to its `writes` takes in the plan the run's
    sizing names, in one plan read: `(plan_rel, updates, missing)` for `_apply_row_writes` (`updates`
    holds only rows that gain a path; `missing` the row ids the plan lacks or whose `writes` is unknown,
    so the caller falls back to `_widen_footprint`); None when the sizing names no readable plan."""
    sizing_rel = run.get("sizing_rel") if run is not None and isinstance(run.get("sizing_rel"), str) else None
    plan_rel, plan, _ = _sizing_plan(root, sizing_rel)
    if plan_rel is None or plan is None:
        return None
    try:
        rows = _spine_rows(plan.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None
    by_id = {r.get("id"): r for r in rows if isinstance(r, dict)} if isinstance(rows, list) else {}
    updates: list[dict] = []
    missing: list[str] = []
    for row_id, paths in wanted_by_row.items():
        row = by_id.get(row_id)
        if row is None or not isinstance(row.get("writes"), list):
            missing.append(row_id)
            continue
        have = [w for w in row["writes"] if isinstance(w, str)]
        seen = {w.replace("\\", "/") for w in have}
        added = [p for p in dict.fromkeys(paths) if p not in seen]
        if added:
            updates.append({"id": row_id, "writes": [*have, *added]})
    return plan_rel, updates, missing


def _apply_row_writes(root: Path, stamp: tuple[str, list]) -> bool:
    """Stamps a `_stamp_for_rows` `(plan_rel, updates)` through `plan.tasks.mutate`; False when the stamp is refused."""
    from coordinator_core.ops import plan_tasks_mutate

    return bool(plan_tasks_mutate._stamp(stamp[0], stamp[1], root, root).get("applied"))


def _drop_ignored_untracked(root: Path, paths: Sequence[str]) -> tuple[list[str], list[str]]:
    """`(kept, dropped)`: `dropped` are `paths` the in-process ignore matcher says are gitignored and
    that the index does not track (`commit_v2._ignored_untracked` refuses them at every checkpoint).
    An undecided verdict or an unreadable index keeps the path."""
    from coordinator_core.git.git_state import read_index_paths
    from coordinator_core.git.ignore_match import IgnoreMatcher

    try:
        matcher = IgnoreMatcher(root)
        tracked = read_index_paths(root)
    except Exception:  # noqa: BLE001 -- keep every path
        return list(paths), []
    kept: list[str] = []
    dropped: list[str] = []
    for p in paths:
        rel = p.replace("\\", "/")
        try:
            verdict = matcher.ignored(rel, False)
        except Exception:  # noqa: BLE001
            verdict = None
        (dropped if verdict and rel not in tracked else kept).append(p)
    return kept, dropped


def _widen_footprint(
    root: Path, run: Optional[Mapping], run_id: str, paths: Sequence[str], why: str, outcome: Optional[dict],
) -> bool:
    """Write one `plan.tasks.mutate` add-task row covering `paths` on the plan the run's sizing names, so
    `run_footprint` (via `_plan_row_writes`) covers them. True on success, recorded on
    `outcome["footprint_widened"]` as `{row, paths}`; False (nothing written) when the sizing names no
    readable plan or the add-task is refused, so the caller keeps its refusal."""
    sizing_rel = run.get("sizing_rel") if run is not None and isinstance(run.get("sizing_rel"), str) else None
    plan_rel, plan, sizing_text = _sizing_plan(root, sizing_rel)
    if plan_rel is None or plan is None or not paths:
        return False
    paths, dropped = _drop_ignored_untracked(root, paths)
    if dropped and outcome is not None:
        outcome.setdefault("footprint_ignored_dropped", []).extend(dropped)
    if not paths:
        return True
    from coordinator_core.ops import plan_tasks_mutate

    try:
        rows = _spine_rows(plan.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return False
    from coordinator_core.ops.dispatch_emit import in_run_widen

    try:
        home = run_dir(root, run_id)
    except LedgerRefused:
        home = None
    taken = {r.get("id") for r in rows if isinstance(r, dict)} if isinstance(rows, list) else set()
    if home is not None:
        taken |= in_run_widen.unwidened_rows(home)
    n = 1
    while f"W{n}" in taken:
        n += 1
    row_id = f"W{n}"
    register = rr.read_register(sizing_text)
    quoted = " ".join(why.split())[:240]
    task = {
        "id": row_id,
        "title": f"Cover {', '.join(paths)} for run {run_id}"[:200],
        "change_kind": "script-edit",
        "surface": paths[0],
        "writes": list(paths),
        "register_rows": [str(register.rows[0][rr.ROW_ID]) if register is not None and register.rows else "R1"],
        "traces_to_brief": f"workflow.revise on {run_id}: {quoted}",
        "model": "sonnet",
        "effort": "high",
        "agent_type": "coordinator:executor",
        "queue_scope": "project",
        "disposition": "open",
        "acceptance": f"The write footprint of run {run_id} covers {', '.join(paths)}.",
        "body": f"{ENGINE_WIDEN_MARKER}{run_id} to widen its footprint.\nRevise: {quoted}\n",
    }
    reply = plan_tasks_mutate._add_task(plan_rel, task, root, root)
    if not reply.get("applied"):
        return False
    # The run's manifest rows are frozen at staging, so the widen record is what carries these paths
    # into the next `measured_rev._run_landing_paths` (a pre-widen `measured-touched.json` goes stale).
    if home is not None:
        for p in paths:
            in_run_widen.record_widen(home, row_id, p)
    if outcome is not None:
        outcome.setdefault("footprint_widened", []).append({"row": row_id, "paths": list(paths)})
    return True


def _engine_row_refusal(row: Mapping) -> Optional[str]:
    """Why `row` is not a removable engine-written widen row, else None."""
    rid = row.get("id")
    body = row.get("body")
    if not (isinstance(rid, str) and _ENGINE_ROW_ID.fullmatch(rid)):
        return "not an engine footprint row (id W<n>)"
    if not (isinstance(body, str) and body.startswith(ENGINE_WIDEN_MARKER)):
        return "not engine-written: its body lacks the workflow.revise marker, so only its owner may change it"
    if row.get("disposition") != "open":
        return f"disposition is {row.get('disposition')!r}, not open"
    return None


def _unwiden_homes(root: Path, run_id: str, run: Mapping, row_id: str) -> list[Path]:
    """Record dirs that hold `row_id`'s widen state: this run's `state/warp` dir and its `scratch/warp`
    twin when present, plus the same two homes of each predecessor run with a live record or a manifest
    row of that id."""
    from coordinator_core.ops.dispatch_emit import in_run_widen
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    def twin(pid: str) -> list[Path]:
        scratch = contained_path(root / RUN_DIR_ROOT / pid, [root / RUN_DIR_ROOT])
        return [scratch] if scratch is not None and scratch.is_dir() else []

    def holds(pdir: Path) -> bool:
        if row_id in in_run_widen.widened_by_row(pdir):
            return True
        try:
            doc = json.loads((pdir / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        rows = doc.get("rows") if isinstance(doc, dict) else None
        return any(isinstance(r, dict) and r.get("id") == row_id for r in rows or [])

    homes = [run_dir(root, run_id), *twin(run_id)]
    for pid, _ in _predecessors(root, run_id, run):
        homes += [h for h in (run_dir(root, pid), *twin(pid)) if holds(h)]
    return list(dict.fromkeys(homes))


def _unwiden_rows(
    root: Path, run_id: str, run: Optional[Mapping], entries: Sequence[Mapping], outcome: Optional[dict],
) -> None:
    """Removes each engine-written widen row of `entries` (`{row, reason}`) from the plan the run's sizing
    names and tombstones its widen records (`in_run_widen.record_unwiden`) in every home that holds the row,
    so `run_footprint` stops covering its paths. Every row is validated by a read before any write; a
    refusal writes nothing. Records `outcome["unwidened"] = [{row, paths, still_covered}]`."""
    from coordinator_core.ops import plan_tasks_mutate
    from coordinator_core.ops.dispatch_emit import in_run_widen

    if run is None:
        raise LedgerRefused(
            "unwiden needs an emitted run: a held, pipeline or bug-blitz run has no footprint rows to withdraw"
        )
    sizing_rel = run.get("sizing_rel") if isinstance(run.get("sizing_rel"), str) else None
    if not sizing_rel:
        raise LedgerRefused("unwiden needs a run bound to a sizing: the widen rows live on its plan")
    plan_rel, plan, _ = _sizing_plan(root, sizing_rel)
    if plan_rel is None or plan is None:
        raise LedgerRefused(f"unwiden needs {sizing_rel} to name a readable plan with a task spine")
    rows = _spine_rows(plan.read_text(encoding="utf-8", errors="replace"))
    if not isinstance(rows, list):
        raise LedgerRefused(f"unwiden needs {plan_rel} to hold a readable task spine")
    ids = [e["row"] for e in entries]
    removed = set(ids)
    by_id = {i: [r for r in rows if isinstance(r, dict) and r.get("id") == i] for i in ids}
    for i in ids:
        if len(by_id[i]) != 1:
            raise LedgerRefused(
                f"unwiden {i}: " + ("no such row on the plan spine" if not by_id[i] else "the plan spine repeats this id")
            )
        reason = _engine_row_refusal(by_id[i][0])
        if reason:
            raise LedgerRefused(f"unwiden {i}: {reason}")
    for r in rows:
        if isinstance(r, dict) and r.get("id") not in removed:
            for edge in r.get("depends_on") or []:
                if plan_tasks_mutate._edge_target(edge) in removed:
                    raise LedgerRefused(
                        f"unwiden {plan_tasks_mutate._edge_target(edge)}: row {r.get('id')!r} depends on it; "
                        "nothing was written"
                    )
    if not any(isinstance(r, dict) and r.get("id") not in removed for r in rows):
        raise LedgerRefused(f"unwiden {', '.join(ids)}: removal would leave the plan spine with no rows; nothing was written")
    dir_ = run_dir(root, run_id)
    declared: dict[str, list[str]] = {}
    for i in ids:
        paths = [w.replace("\\", "/") for w in by_id[i][0].get("writes") or [] if isinstance(w, str)]
        paths += in_run_widen.widened_by_row(dir_).get(i, [])
        declared[i] = list(dict.fromkeys(paths))
        for home in _unwiden_homes(root, run_id, run, i):
            in_run_widen.record_unwiden(home, i)
            declare_write(home / in_run_widen.WIDEN_RECORD_NAME)
    reply = plan_tasks_mutate._remove_tasks(
        plan_rel, ids, root, root, refuse=lambda r: _engine_row_refusal(r) if r.get("id") in removed else None,
    )
    if not reply.get("applied"):
        raise LedgerRefused(str(reply.get("error") or "unwiden: the plan refused the removal"))
    declare_write(plan)
    footprint = run_footprint(root, dir_, sizing_rel)
    if footprint is None:
        plan_files, plan_dirs = _plan_row_writes(root, sizing_rel)
        footprint = ({*_sizing_writes(root, sizing_rel), *plan_files}, plan_dirs)
    files, dirs = footprint
    if outcome is not None:
        outcome["unwidened"] = [
            {
                "row": i,
                "paths": declared[i],
                "still_covered": [p for p in declared[i] if p in files or any(p.startswith(d + "/") for d in dirs)],
            }
            for i in ids
        ]


_MOVE_KEYS = ("path", "from", "to", "reason")


def _validate_move_widened(raw: object) -> dict:
    """The `{path, from, to, reason}` of a `move_widened` param with `path` normalised; LedgerRefused on a
    non-object, an unknown key, an empty field, an unsafe path or `from` equal to `to`."""
    from coordinator_core.ops.dispatch_emit import run_artifacts

    shape = "move_widened must be an object {path, from, to, reason}, all non-empty strings"
    if not isinstance(raw, Mapping) or set(raw) - set(_MOVE_KEYS):
        raise LedgerRefused(shape)
    out: dict = {}
    for key in _MOVE_KEYS:
        val = raw.get(key)
        if not (isinstance(val, str) and val.strip()):
            raise LedgerRefused(shape)
        out[key] = val.strip()
    norm = run_artifacts._norm_rel(out["path"])
    if norm is None:
        raise LedgerRefused(f"move_widened path {out['path']!r} is not a clean repo-relative path")
    out["path"] = norm
    if out["from"] == out["to"]:
        raise LedgerRefused(f"move_widened from and to are the same row {out['from']!r}")
    return out


def _run_homes(root: Path, pid: str) -> list[Path]:
    """The record dirs of run `pid`: its `run_dir` and its `scratch/warp` twin when that exists."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    homes = [run_dir(root, pid)]
    scratch = contained_path(root / RUN_DIR_ROOT / pid, [root / RUN_DIR_ROOT])
    if scratch is not None and scratch.is_dir():
        homes.append(scratch)
    return list(dict.fromkeys(homes))


def _jsonl(path: Path) -> list[dict]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return []
    out = []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def _lineage_evidence(root: Path, run_id: str, run: Mapping) -> list[dict]:
    """Per run of the lineage, oldest first and this run last: `{manifest: {row: {paths}} | None,
    admitted: {(row, path)}, lines: [parsed widen-record lines in file order]}`, each read once. The widen
    record is read from the run's `state/warp` dir and its `scratch/warp` twin; a twin line the state record
    lacks follows it."""
    from coordinator_core.ops.dispatch_emit import in_run_widen, run_add_writes

    def norm(raw: object) -> str:
        return raw.replace("\\", "/") if isinstance(raw, str) else ""

    def key(rec: dict) -> str:
        return json.dumps({k: v for k, v in rec.items() if k != "at"}, sort_keys=True)

    evidence = []
    for pid in [*(p for p, _ in reversed(_predecessors(root, run_id, run))), run_id]:
        homes = _run_homes(root, pid)
        manifest = None
        for home in homes:
            try:
                doc = json.loads((home / "manifest.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            rows = doc.get("rows") if isinstance(doc, dict) else None
            if isinstance(rows, list):
                manifest = {
                    r["id"]: {norm(w) for w in r.get("writes") or [] if isinstance(w, str)}
                    for r in rows if isinstance(r, dict) and isinstance(r.get("id"), str)
                }
                break
        admitted = set()
        lines: list[dict] = []
        seen: set[str] = set()
        for home in homes:
            for name in (run_add_writes.WIDEN_ROW_FILE, run_add_writes.ADD_WRITES_FILE):
                for rec in _jsonl(home / name):
                    if isinstance(rec.get("chunk"), str) and isinstance(rec.get("path"), str):
                        admitted.add((rec["chunk"], norm(rec["path"])))
            for rec in _jsonl(home / in_run_widen.WIDEN_RECORD_NAME):
                k = key(rec)
                if k not in seen:
                    seen.add(k)
                    lines.append(rec)
        evidence.append({"manifest": manifest, "admitted": admitted, "lines": lines})
    return evidence


def _widen_state(evidence: Sequence[Mapping], plan_rows: Sequence, row_id: str, path: str) -> str:
    """`widened`, `planned` or `none` for `(row_id, path)`: the plan's "Planned or widened" table, walking the
    lineage oldest first, within a run the manifest, then the admitted lines, then the widen record in file
    order. A move line that took the path from the row ends its hold."""
    engine = bool(_ENGINE_ROW_ID.fullmatch(row_id))
    state = "none"
    listed = False
    taken = False
    for ev in evidence:
        manifest = ev["manifest"]
        has_row = manifest is not None and row_id in manifest
        if has_row and path in manifest[row_id]:
            listed = True
            if not engine and state != "widened":
                state = "planned"
        if (row_id, path) in ev["admitted"] and not listed:
            state, taken = "widened", False
        for rec in ev["lines"]:
            move = rec.get("move")
            if isinstance(move, str) and move == path and "row" not in rec and "path" not in rec:
                if rec.get("from") == row_id:
                    state, taken = "none", True
                elif rec.get("to") == row_id:
                    if state != "planned":
                        state, taken = "widened", False
            elif isinstance(rec.get("unwiden"), str) and rec["unwiden"] == row_id and "row" not in rec:
                state = "none"
            elif rec.get("row") == row_id and isinstance(rec.get("path"), str) and rec["path"].replace("\\", "/") == path:
                if engine or (has_row and path not in manifest[row_id]):
                    state, taken = "widened", False
    if state == "none" and not taken:
        for row in plan_rows:
            if isinstance(row, dict) and row.get("id") == row_id:
                listed_in_plan = any(
                    isinstance(w, str) and w.replace("\\", "/") == path for w in row.get("writes") or []
                )
                if listed_in_plan:
                    state = "widened" if engine else "planned"
    return state


def _move_widened(
    root: Path, run_id: str, run: Optional[Mapping], entry: Mapping, outcome: Optional[dict],
) -> None:
    """Moves one widened path between two open rows of the run's plan spine: every check first (a refusal
    writes nothing), then one locked plan write (`plan_tasks_mutate._move_write`), then the move line in the
    run's widen record (`in_run_widen.record_move`), last, so a repeat after an interruption still finds an
    unfinished move. An emptied engine-written `W<n>` source leaves the plan and the line is `retired`.
    Records `outcome["move_widened"]`."""
    from coordinator_core.ops import plan_tasks_mutate
    from coordinator_core.ops.dispatch_emit import in_run_widen, run_add_writes

    path, src, dst, reason = entry["path"], entry["from"], entry["to"], entry["reason"]
    pre = f"move_widened refused: {path} from {src} to {dst}: "
    if run is None:
        raise LedgerRefused(pre + "needs an emitted run: a held, pipeline or bug-blitz run has no plan rows to move between")
    sizing_rel = run.get("sizing_rel") if isinstance(run.get("sizing_rel"), str) else None
    if not sizing_rel:
        raise LedgerRefused(pre + "needs a run bound to a sizing: the rows live on its plan")
    plan_rel, plan, _ = _sizing_plan(root, sizing_rel)
    rows = _spine_rows(plan.read_text(encoding="utf-8", errors="replace")) if plan is not None else None
    if plan_rel is None or plan is None or not isinstance(rows, list):
        raise LedgerRefused(pre + f"needs {sizing_rel} to name a readable plan with a task spine")
    witness = run_add_writes.witness(root)
    if witness is None:
        raise LedgerRefused(pre + "needs a witness: no resolvable EM session")
    dir_ = run_dir(root, run_id)
    by_id = {i: [r for r in rows if isinstance(r, dict) and r.get("id") == i] for i in (src, dst)}
    dst_plans_path = bool(by_id[dst]) and any(
        isinstance(w, str) and w.replace("\\", "/") == path for w in by_id[dst][0].get("writes") or []
    )
    retired_repeat = (
        not by_id[src] and len(by_id[dst]) == 1 and bool(_ENGINE_ROW_ID.fullmatch(src)) and dst_plans_path
        and path in in_run_widen.widened_by_row(dir_).get(src, [])
    )
    for rid in (src, dst):
        if len(by_id[rid]) != 1 and not (retired_repeat and rid == src):
            raise LedgerRefused(
                pre + (f"row {rid} is not on the plan spine" if not by_id[rid] else f"row {rid} appears more than once on the plan spine")
            )
        if by_id[rid] and str(by_id[rid][0].get("disposition") or "open") not in ("open", "coded"):
            raise LedgerRefused(pre + f"row {rid} is closed (disposition {by_id[rid][0].get('disposition')!r})")
    foreign = run_add_writes.foreign_owned(root, run_id, [path])
    if foreign:
        raise LedgerRefused(pre + "; ".join(f"{p} is owned by live run {r}" for p, r in foreign.items()))
    if not retired_repeat:
        evidence = _lineage_evidence(root, run_id, run)
        state = _widen_state(evidence, rows, src, path)
        if state == "none":
            holders = [
                r["id"] for r in rows if isinstance(r, dict) and isinstance(r.get("id"), str) and r["id"] != src
                and _widen_state(evidence, rows, r["id"], path) != "none"
            ]
            tail = f"; row {holders[0]} holds it now" if holders else ""
            raise LedgerRefused(pre + f"row {src} never held widened path {path}{tail}")
        if state == "planned":
            raise LedgerRefused(pre + f"{path} is row {src}'s own planned write; only a widened path moves")

    def refuse(src_row: Mapping, dst_row: Mapping) -> Optional[str]:
        for r in (src_row, dst_row):
            if str(r.get("disposition") or "open") not in ("open", "coded"):
                return f"row {r.get('id')} is closed"
        return None

    removed_row = False
    if not retired_repeat:
        drop = _engine_row_refusal(by_id[src][0]) is None
        reply = plan_tasks_mutate._move_write(plan_rel, path, src, dst, root, root, drop_emptied=drop, refuse=refuse)
        if reply.get("error"):
            raise LedgerRefused(pre + str(reply["error"]))
        removed_row = bool(reply.get("removed_row"))
        declare_write(plan)
    retired = removed_row or retired_repeat
    for home in _run_homes(root, run_id):
        if home != dir_ and path in in_run_widen.widened_by_row(home).get(src, []):
            in_run_widen.record_move(home, path, src, dst, reason=reason, witness=witness, retired=retired)
    in_run_widen.record_move(dir_, path, src, dst, reason=reason, witness=witness, retired=retired)
    if outcome is not None:
        outcome["move_widened"] = {
            "path": path, "from": src, "to": dst, "reason": reason, "witness": witness,
            "retired_row": src if retired else None,
        }


def _footprint_route(run_id: str, paths: Sequence[str]) -> str:
    return (
        f"run {run_id}'s write footprint is frozen at its manifest and does not cover {', '.join(paths)}; "
        "a refire of the same sizing cannot reach them. Send the widened scope as a follow-up ask "
        "(a new ask naming those files), or cover them with a `plan.tasks.mutate` add-task row and refire."
    )


def pm_words(sizing: Optional[Mapping]) -> list[str]:
    """The PM's own words a sizing records: its `pm_verbatims` texts, else a PM-verbatim `intent`.
    Never the EM's paraphrase: an `em-elaborated` intent is left out."""
    sizing = sizing or {}
    quotes: list[str] = []
    for item in sizing.get("pm_verbatims") or []:
        text = item.get("text") if isinstance(item, Mapping) else None
        if isinstance(text, str) and text.strip():
            quotes.append(text.strip())
    intent = sizing.get("intent")
    if not quotes and sizing.get("intent_source") == "pm-verbatim" and isinstance(intent, str) and intent.strip():
        quotes.append(intent.strip())
    return quotes


def _sizing_path(root: Path, sizing_rel: str) -> Path:
    from coordinator_core.session.record_homes import home_dir

    # A Windows caller's repo-relative path arrives with `\`; on POSIX that is a filename byte, not a
    # separator, so the same sizing would read as missing on the Mac box.
    sizing_rel = sizing_rel.replace("\\", "/")
    found = contained_path(Path(root) / sizing_rel, [Path(home_dir(str(root), "sizings"))])
    if found is not None and found.is_file():
        return found
    # Trap: the archive probe is a basename rglob, so it runs only on a live miss. Writers
    # (_mutate_register, locked_rmw, apply_verdict) edit the archived record in place; that is
    # intended -- the archive is the sizing's home once the review stamp moves it.
    from coordinator_core.ops._sizing_citation import resolve_sizing_citation

    archived = resolve_sizing_citation(root, sizing_rel)
    if archived is not None and archived.is_file():
        archive_root = Path(root) / "archive" / "sizings"
        contained = contained_path(archived, [archive_root])
        if contained is not None:
            # Trap: the citation resolver's month stat-probe wins before it counts copies, so a
            # writer here would silently pick one of several same-basename archive records.
            copies = [p for p in archive_root.rglob(archived.name) if p.is_file()]
            if len(copies) > 1:
                raise LedgerRefused(
                    f"sizing {sizing_rel!r} matches {len(copies)} archived records; "
                    "remove the duplicate under archive/sizings before writing"
                )
            return contained
        # A cite from before the month shard resolves to the live record, not the archive.
        live = contained_path(archived, [Path(home_dir(str(root), "sizings"))])
        if live is not None:
            return live
    raise LedgerRefused(f"sizing {sizing_rel!r} {_SIZING_ABSENT_TAIL}")


_SIZING_ABSENT_TAIL = "is not a file under the sizings home or the sizings archive"


def sizing_is_missing(root: Path, sizing_rel: str) -> bool:
    """True when `sizing_rel` resolves neither under the sizings home nor in the sizings archive.
    An ambiguous archive match is present, not missing."""
    try:
        _sizing_path(Path(root), sizing_rel)
    except LedgerRefused as exc:
        return _SIZING_ABSENT_TAIL in str(exc)
    return False


def _refuse_halted_missing_sizing(root: Path, dir_: Path, run_id: str, run: Optional[Mapping]) -> None:
    """Refuse a revise on a live-halted run whose bound sizing is gone, naming the new-linked-ask route.
    Runs before any write, so no note or inbox line lands on a run that cannot be re-emitted."""
    from coordinator_core.ops.dispatch_emit import halted_run

    try:
        marker = halted_run.read_strict(dir_)
    except ValueError:
        return
    if marker is None or marker.get("status") != halted_run.STATUS_HALTED:
        return
    rel = marker.get("sizing_rel") or (run or {}).get("sizing_rel")
    if isinstance(rel, str) and rel and sizing_is_missing(root, rel):
        raise LedgerRefused(halted_run.missing_sizing_route(root, run_id, rel))


def _withheld_revision(row: Mapping) -> Optional[str]:
    """The tail (`out_of_scope`, or a legacy revision row id) of a deferred row's
    `workflow.revise:<run id>:<tail>` ruling ref, else None. The run id is provenance: the ruling
    withholds the row for every run bound to the sizing."""
    ruling = row.get(rr.ROW_RULING)
    ref = ruling.get(rr.RULING_REF) if isinstance(ruling, Mapping) else None
    if row.get(rr.ROW_STATUS) != rr.STATUS_DEFERRED or not isinstance(ref, str):
        return None
    head, _, rest = ref.partition(":")
    run_id, _, tail = rest.partition(":")
    return tail if head == REVISE_REF and run_id and tail else None


def ruled_out_ids(rows: Sequence[Mapping]) -> tuple[str, ...]:
    """Ids of the rows a recorded `workflow.revise` ruling withholds, in register order."""
    return tuple(
        str(r.get(rr.ROW_ID)) for r in rows
        if not rr.pm_obligation(r.get(rr.ROW_ANCHOR)) and _withheld_revision(r)
    )


def _blocking_runs(value: object) -> list[str]:
    """The non-blank run ids of a verdict item's `blocking_run_ids` (a list, or one string)."""
    raw = [value] if isinstance(value, str) else value if isinstance(value, (list, tuple)) else []
    return [r.strip() for r in raw if isinstance(r, str) and r.strip()]


def _deferral_fields(row: Mapping) -> tuple[str, str, list[str]]:
    """`(deferrer, reason, blocking run ids)` of a `deferred` verdict item; blank or absent is `""`/`[]`."""
    who, why = row.get(DEFERRER_KEY), row.get(DEFERRAL_REASON_KEY)
    return (
        " ".join(who.replace(":", " ").split()) if isinstance(who, str) else "",
        why.strip() if isinstance(why, str) else "",
        _blocking_runs(row.get(BLOCKING_RUNS_KEY)),
    )


def _deferral_ruling(deferrer: str, reason: str, blocking: Sequence[str], on: str) -> dict:
    """The `ruling` a `deferred` verdict leaves on its register row."""
    who = " ".join(deferrer.replace(":", " ").split())
    return {
        rr.RULING_SOURCE: "apm", rr.RULING_QUOTE: reason,
        rr.RULING_REF: f"{DEFERRED_REF}:{who}:{','.join(blocking)}", rr.RULING_ON: on,
    }


def _deferral_reason(row: Mapping) -> Optional[str]:
    """The open-row reason of a register row deferred by a `deferred` verdict (`_deferral_ruling`), else None."""
    ruling = row.get(rr.ROW_RULING)
    if row.get(rr.ROW_STATUS) != rr.STATUS_DEFERRED or not isinstance(ruling, Mapping):
        return None
    ref, quote = ruling.get(rr.RULING_REF), ruling.get(rr.RULING_QUOTE)
    head, _, rest = ref.partition(":") if isinstance(ref, str) else ("", "", "")
    if head != DEFERRED_REF:
        return None
    who, _, blocking = rest.partition(":")
    return f"deferred by {who}: {quote} (blocked by {blocking})"


def _ledger_of(rows: Sequence[Mapping], all_of: bool, sizing_rel: Optional[str]) -> Ledger:
    items = []
    withheld = []
    disputed = []
    post_landing = []
    for row in rows:
        if row.get(rr.ROW_STATUS) in (rr.STATUS_DEFERRED, rr.STATUS_WAIVED):
            if rr.pm_obligation(row.get(rr.ROW_ANCHOR)):
                disputed.append(str(row.get(rr.ROW_ID)))
            else:
                revision = _withheld_revision(row)
                deferral = _deferral_reason(row)
                if revision:
                    reason = "withheld by out-of-scope ruling" if revision == OUT_OF_SCOPE_REF else f"withheld by revision {revision}"
                    withheld.append({"id": str(row.get(rr.ROW_ID)), "reason": reason})
                elif deferral:
                    withheld.append({"id": str(row.get(rr.ROW_ID)), "reason": deferral})
                continue
        origin, at = _origin(row.get(rr.ROW_ANCHOR))
        anchor = row.get(rr.ROW_ANCHOR)
        discharge = row.get(rr.ROW_SANDBOX_DISCHARGE)
        items.append(Item(
            str(row.get(rr.ROW_ID)), str(row.get(rr.ROW_TEXT) or ""), origin, at,
            anchor if isinstance(anchor, str) else "", _sender(anchor),
            discharge if discharge in rr.SANDBOX_DISCHARGE_KINDS else "",
        ))
        if rr.is_post_landing(row) and row.get(rr.ROW_STATUS) != rr.STATUS_MET:
            post_landing.append(str(row.get(rr.ROW_ID)))
    all_of = all_of or any(i.origin == ORIGIN_PM_VERBATIMS for i in items)  # PM words are never optional
    return Ledger(
        tuple(items), all_of, sizing_rel, tuple(withheld), tuple(disputed), post_landing=tuple(post_landing),
    )


def ledger_ids(rows: Sequence[Mapping]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """`(item_ids, withheld_ids)` of the ledger `_ledger_of` builds from `rows`, in register order:
    the rows the verify leg must judge, and the rows a recorded out-of-scope ruling withholds."""
    ledger = _ledger_of(rows, False, None)
    return tuple(i.id for i in ledger.items), tuple(w["id"] for w in ledger.withheld)


def _next_id(rows: Sequence[Mapping], used: Optional[set] = None) -> str:
    """`R<n>` for the first free n from `len(rows) + 1`; a caller adding many rows passes its running `used` ids."""
    if used is None:
        used = {str(r.get(rr.ROW_ID)) for r in rows}
    n = len(rows) + 1
    while f"R{n}" in used:
        n += 1
    return f"R{n}"


def _validated(text: str, register_body: Optional[Mapping] = None) -> str:
    """`text` when it validates against the sizing schema, else MutateAbort. `register_body` is the
    register mapping `text` was written with: given, the register block of `text` is not parsed back."""
    import yaml

    from coordinator_core.frontmatter.schema_validate import format_validation_errors, validate_frontmatter
    from coordinator_core.locked_write import MutateAbort

    try:
        if register_body is None:
            obj = _yaml_safe_load(text) or {}
        else:
            obj = _yaml_safe_load(rr.without_register_block(text)) or {}
            if isinstance(obj, dict):
                obj[rr.REGISTER_KEY] = register_body
        if isinstance(obj, dict):
            # `family` routes the family-stage arm and is not in the vendored schema.
            obj = {k: v for k, v in obj.items() if k != "family"}
        errors = validate_frontmatter(obj, _SIZING_SCHEMA)
    except Exception as exc:  # noqa: BLE001 -- surfaced as a refusal
        raise MutateAbort(f"register write refused: {exc}")
    if errors:
        raise MutateAbort(f"register write refused: {format_validation_errors(errors)}")
    return text


_SHIPPED_STATUS_LINE = re.compile(r"^status:[ \t]*[\"']?shipped[\"']?(?=[ \t]*(?:#|$))", re.MULTILINE)


def _reopened(text: str, rows: Sequence[Mapping]) -> str:
    """`text` with a top-level `status: shipped` moved back to `routed` when `rows` holds a row the
    schema's shipped rule refuses (not met-and-wired, not deferred/waived with a ruling): a
    requirement landing on a shipped sizing reopens it."""
    if not _SHIPPED_STATUS_LINE.search(text):
        return text
    satisfied = all(
        (r.get(rr.ROW_STATUS) == rr.STATUS_MET and r.get(rr.ROW_WIRED) is True)
        or (r.get(rr.ROW_STATUS) in (rr.STATUS_DEFERRED, rr.STATUS_WAIVED) and r.get(rr.ROW_RULING))
        for r in rows
    )
    return text if satisfied else _SHIPPED_STATUS_LINE.sub("status: routed", text, count=1)


#: Total wall time `_mutate_register` keeps retrying a lock timeout (sidecar open stall or held
#: lock) before it refuses; each attempt is itself bounded by `locked_write`'s own deadlines.
SIDECAR_RETRY_BUDGET_SECS: float = 4.0
SIDECAR_RETRY_PAUSE_SECS: float = 0.05


_UNSET = object()


def _file_key(path: Path) -> Optional[tuple[int, int]]:
    """`(mtime_ns, size)` of `path`, None when it cannot be stat'd."""
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


def _mutate_register(
    root: Path, sizing_rel: str, edit, *, unrelated: Sequence[Mapping] = (),
    snapshot: Optional[tuple[Sequence[Mapping], Optional[tuple[int, int]]]] = None,
    extra_sources: Sequence[Mapping] = (),
) -> list[dict]:
    """Apply `edit(rows) -> rows | None` to the sizing's register under the file lock; None or an
    unchanged list writes nothing. `unrelated` entries (`{turn, reason}`) join the register's
    `unrelated_turns` when rows were written. `extra_sources` (`{doc, ref}`) join its `sources`
    by `doc` when absent, and alone make the write happen. Returns the rows on disk afterwards.

    `snapshot` is `(rows, file key)` of a register this call already parsed: when the sizing file still
    has that key and `edit` leaves those rows unchanged, nothing is read, locked or written and the
    snapshot rows are returned (an `edit` that refuses, or any change to the file, takes the locked path)."""
    from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw

    path = _sizing_path(root, sizing_rel)
    if snapshot is not None and not unrelated and snapshot[1] is not None and _file_key(path) == snapshot[1]:
        held = [dict(r) for r in snapshot[0]]
        try:
            trial = edit([dict(r) for r in held])
        except MutateAbort:
            trial = _UNSET
        if trial is None or trial == held:
            return held
    out: dict = {"rows": []}

    def mutate(old: str) -> str:
        register = rr.read_register(old)
        rows = [dict(r) for r in register.rows] if register is not None else []
        raw = dict(register.raw) if register is not None else {}
        new_rows = edit([dict(r) for r in rows])
        out["rows"] = rows
        listed = {e.get("turn") for e in raw.get(rr.UNRELATED_TURNS_KEY) or [] if isinstance(e, dict)}
        fresh = [e for e in unrelated if e["turn"] not in listed]
        sources = [s for s in raw.get(rr.SOURCES_KEY) or [] if isinstance(s, dict)]
        held_docs = {s.get("doc") for s in sources}
        fresh_sources = [dict(s) for s in extra_sources if s.get("doc") and s.get("doc") not in held_docs]
        if new_rows is None or (new_rows == rows and not fresh and not fresh_sources):
            return old
        sources.extend(fresh_sources)
        if not any(s.get("doc") == sizing_rel for s in sources):
            sources.append({"doc": sizing_rel, "ref": "pm_verbatims, ask, workflow.revise"})
        block = {**raw, rr.SOURCES_KEY: sources, rr.ROWS_KEY: new_rows}
        if unrelated:
            waived = [e for e in raw.get(rr.UNRELATED_TURNS_KEY) or [] if isinstance(e, dict)]
            have_turns = {e.get("turn") for e in waived}
            waived += [dict(e) for e in unrelated if e["turn"] not in have_turns]
            block[rr.UNRELATED_TURNS_KEY] = waived
        crlf = "\r\n" in old
        written, body = rr.write_register_text_and_body(old.replace("\r\n", "\n"), block, datetime.now(timezone.utc))
        new = _validated(_reopened(written, new_rows), body)
        out["rows"] = new_rows
        return new.replace("\n", "\r\n") if crlf else new

    started = time.monotonic()
    while True:
        try:
            locked_rmw(path, mutate, repo_root=Path(root))
            break
        except MutateAbort as exc:
            raise LedgerRefused(str(exc.args[0]) if exc.args else "register write refused") from exc
        except LockTimeout as exc:
            # A timeout ran before any read or write, so a retry is exact; one transient stall
            # must not cost the run.
            if time.monotonic() - started + SIDECAR_RETRY_PAUSE_SECS >= SIDECAR_RETRY_BUDGET_SECS:
                raise LedgerRefused(f"timed out waiting for the lock on {sizing_rel}: {exc}") from exc
            time.sleep(SIDECAR_RETRY_PAUSE_SECS)
    return out["rows"]


def _quotes(ask: str, turn_text: str) -> bool:
    """True when the run's ask is, contains, or quotes the PM turn."""
    from coordinator_core.ops.baton_pm_turns import quotes_turn

    a, t = " ".join(ask.lower().split()), " ".join(turn_text.lower().split())
    return bool(a and t and (a in t or t in a)) or quotes_turn(ask, turn_text)


def _session_turns(root: Path) -> list[tuple[int, str]]:
    """The session's recorded PM turns as `(turn, prompt)`; empty when no session resolves."""
    from coordinator_core.ops.baton_pm_turns import read_turns

    try:
        found = read_turns(cwd=str(root), all_turns=True)["turns"]
    except Exception:  # noqa: BLE001 -- no session log: nothing proves a turn foreign
        return []
    return [(t["turn"], str(t.get("prompt") or "")) for t in found if isinstance(t.get("turn"), int)]


def _norm(text: object) -> str:
    return " ".join(str(text).split())


def _is_pm_row(row: Mapping) -> bool:
    """True for a register row whose origin is the PM's verbatim (`pm_verbatims`, with or without a turn)."""
    anchor = str(row.get(rr.ROW_ANCHOR) or "")
    return anchor == ORIGIN_PM_VERBATIMS or anchor.startswith(ORIGIN_PM_VERBATIMS + " turn ")


def pm_ruling_rows(rows: Sequence[Mapping], exclude_ids: Sequence[str] = ()) -> list[Mapping]:
    """PM-origin register rows that are themselves a recorded PM ruling (a `ruling` of source `pm`).
    A ruling stamped by `workflow.revise` out_of_scope is bound to the rows it deferred and is
    never a ruling for another row."""
    out = []
    for r in rows:
        ruling = r.get(rr.ROW_RULING)
        if not _is_pm_row(r) or str(r.get(rr.ROW_ID)) in exclude_ids or not isinstance(ruling, Mapping):
            continue
        if ruling.get(rr.RULING_SOURCE) != "pm" or str(ruling.get(rr.RULING_REF) or "").startswith(f"{REVISE_REF}:"):
            continue
        out.append(r)
    return out


def pm_ruling_held(rows: Sequence[Mapping], quote: str, exclude_ids: Sequence[str] = ()) -> bool:
    """True when normalized `quote` is the words of a PM ruling row on the register, other than `exclude_ids`.
    With an empty `quote`, True when any such ruling row exists."""
    held = pm_ruling_rows(rows, exclude_ids)
    if not quote:
        return bool(held)
    return any(
        _quotes_pm_turn(quote, _norm(words))
        for r in held for words in (r.get(rr.ROW_TEXT) or "", (r.get(rr.ROW_RULING) or {}).get(rr.RULING_QUOTE) or "")
    )


_MIN_FOREIGN_MATCH = 12  # a shorter turn ("ok", "do it") sits inside too many texts to prove identity


def _quotes_pm_turn(quote: str, held: str) -> bool:
    """True when normalized `quote` is a PM turn's words: the whole turn, a quote enclosing it, or a
    fragment covering at least half of it (a stray few words of a long turn prove nothing)."""
    if len(quote) < _MIN_FOREIGN_MATCH or not held:
        return False
    return quote == held or held in quote or (quote in held and 2 * len(quote) >= len(held))


def _int_turn(value: object) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def foreign_turns(
    root: Path, sizing: Optional[Mapping], ask_text: Optional[str], relayed_text: Optional[str],
) -> dict[int, str]:
    """`{turn: normalised text}` of the sizing's embedded PM turns that provably belong to another
    run. One-turn sizing: the lone turn, when the ask does not quote it and quotes a different
    recorded session turn (the sizing embedded the newest turn by recency). Multi-turn sizing: an
    embedded turn the ask does not quote that matches a recorded session turn preceding every
    session turn the ask quotes; a later turn (a follow-up) is never foreign. Empty for a relayed
    run, a run without an ask, or an ask no recorded session turn quotes. A PM turn not proven
    foreign is this run's requirement and seeds a row."""
    if (relayed_text and relayed_text.strip()) or not (ask_text and ask_text.strip()):
        return {}
    embedded = [
        (n, str(v.get("text") or ""))
        for v in (sizing or {}).get("pm_verbatims") or []
        if isinstance(v, Mapping) and (n := _int_turn(v.get("turn"))) is not None
    ]
    turns = [(n, t) for n, t in embedded if not _quotes(ask_text, t)]
    if not turns:
        return {}
    from coordinator_core.ops.baton_pm_turns import quotes_turn

    # Proof of "another run's turn" uses the word-run rule only: a short turn ("ok", "do it")
    # that happens to sit inside the ask must not prove a turn foreign.
    session = _session_turns(root)
    quoted = [n for n, text in session if quotes_turn(ask_text, text)]
    if not quoted:
        return {}
    if len(embedded) == 1:
        lone, text = turns[0]
        return {lone: _norm(text)} if any(n != lone for n in quoted) else {}
    earliest = min(quoted)
    recorded = {n: _norm(text) for n, text in session}
    out: dict[int, str] = {}
    for n, text in turns:
        mine, theirs = _norm(text), recorded.get(n, "")
        if min(len(mine), len(theirs)) < _MIN_FOREIGN_MATCH or not (mine in theirs or theirs in mine):
            continue
        if n < earliest or not _shares_content_word(ask_text, mine):
            out[n] = mine
    return out


_CONTENT_WORD = re.compile(r"[a-z0-9]{5,}")
#: Invective is emphasis, never content: dropped from the overlap so a shared curse neither makes
#: a turn "related" nor hides the instruction words that do.
_INVECTIVE_WORDS = frozenset(
    "fucking fucked fuckin shitty stupid idiot idiots idiotic moron morons useless garbage "
    "damnit goddamn damned bullshit crappy pathetic ridiculous".split()
)


def _shares_content_word(ask: str, turn_text: str) -> bool:
    """True when the turn and the ask share a word of five or more characters: the mark of a
    follow-up, as opposed to an unrelated session turn (a question about token usage).
    Lexical and lenient: one shared generic word keeps a turn coverable. Invective words never count."""

    def words(text: str) -> set:
        return set(_CONTENT_WORD.findall(text.lower())) - _INVECTIVE_WORDS

    return bool(words(ask) & words(turn_text))


FOREIGN_TURN_REASON = "another run's PM turn: the run's ask neither quotes nor addresses it"


def _append_rows(
    root: Path, sizing_rel: str, entries: Sequence[tuple[str, str]], *, drop_turns: Optional[Mapping[int, str]] = None,
    withhold: Optional[Mapping] = None,
    plan_rows: Sequence[tuple[str, str]] = (), reuse: Optional[dict] = None, retract_row: Optional[str] = None,
    snapshot: Optional[tuple[Sequence[Mapping], Optional[tuple[int, int]]]] = None, garbage: bool = False,
) -> list[dict]:
    """Append one open row per `(text, anchor)`; a PM-word or ask row already on the register
    (same verbatim text) is not added twice, a revision always is, unless `reuse` is a dict: then a
    revision whose text equals a live (open, partial or met) revision row adds nothing and
    `reuse["id"]` receives that row's id. A revision row re-anchored to `pm_verbatims` also sets
    `reuse["at"]` to the time its old anchor held. `retract_row` (a row id) deletes that row in the same
    write, refusing unless it is an open, unclaimed revision row; with `garbage` it drops any row
    whose origin is not in `GARBAGE_PROTECTED_ORIGINS`, whatever its status or claim. `drop_turns` (`{turn: text}`)
    removes the open, unclaimed rows derived from those PM turns and lists them in
    `unrelated_turns`. `withhold` (`{"ids": [...], "run_id", "verbatim"}`) defers the named rows
    with a ruling quoting the verbatim, in the same register write; it appends no row itself, and
    when every named row is already deferred and no entry is added the write is skipped. An
    unknown id or a met/waived row refuses the whole write."""

    drop_turns = drop_turns or {}

    def edit(rows: list[dict]) -> list[dict]:
        named = list((withhold or {}).get("ids") or [])
        by_id = {str(r.get(rr.ROW_ID)): r for r in rows}
        unknown = [i for i in dict.fromkeys(named) if i not in by_id]
        if unknown:
            raise MutateAbort(f"out_of_scope names no register row: {', '.join(unknown)}")
        for rid in named:
            if rr.pm_obligation(by_id[rid].get(rr.ROW_ANCHOR)):
                raise MutateAbort(f"out_of_scope {rid}: {rr.PM_DISPOSITION_REASON}; a PM verbatim quote alone is insufficient")
        closed = [i for i in dict.fromkeys(named) if by_id[i].get(rr.ROW_STATUS) in (rr.STATUS_MET, rr.STATUS_WAIVED)]
        if closed:
            raise MutateAbort(f"out_of_scope names a row already {by_id[closed[0]].get(rr.ROW_STATUS)}: {', '.join(closed)}")
        pm_named = [
            i for i in dict.fromkeys(named)
            if _is_pm_row(by_id[i]) and by_id[i].get(rr.ROW_STATUS) != rr.STATUS_DEFERRED
        ]
        if pm_named:
            quote = _norm((withhold or {}).get("verbatim") or "")
            if not pm_ruling_held(rows, quote, exclude_ids=pm_named):
                raise MutateAbort(
                    f"out_of_scope names PM-origin row(s) {', '.join(pm_named)} but no PM verbatim ruling them out is on "
                    "the run: deliver the row, or record it delivered by another run's sha"
                )
        if drop_turns:
            anchors = {f"{ORIGIN_PM_VERBATIMS} turn {n}" for n in drop_turns}
            texts = set(drop_turns.values())
            rows = [
                r for r in rows
                if not (
                    (
                        str(r.get(rr.ROW_ANCHOR) or "") in anchors
                        or (r.get(rr.ROW_ANCHOR) == ORIGIN_PM_VERBATIMS and _norm(r.get(rr.ROW_TEXT) or "") in texts)
                    )
                    and r.get(rr.ROW_STATUS) == rr.STATUS_OPEN and not r.get(rr.ROW_CLAIMED_BY)
                )
            ]
        if retract_row is not None and garbage:
            target = by_id.get(retract_row)
            if target is None:
                raise MutateAbort(f"retract_row names no register row: {retract_row}")
            if _origin(target.get(rr.ROW_ANCHOR))[0] in GARBAGE_PROTECTED_ORIGINS:
                raise MutateAbort(
                    f"retract_row {retract_row} is a {_origin(target.get(rr.ROW_ANCHOR))[0]} row: engine_garbage drops "
                    "only a non-PM revision row; a PM requirement is ruled out by the PM"
                )
            rows = [r for r in rows if str(r.get(rr.ROW_ID)) != retract_row]
        elif retract_row is not None:
            target = by_id.get(retract_row)
            if target is None:
                raise MutateAbort(f"retract_row names no register row: {retract_row}")
            if _origin(target.get(rr.ROW_ANCHOR))[0] not in RETRACTABLE_ORIGINS:
                raise MutateAbort(
                    f"retract_row {retract_row} is not a revision or relayed row: only those can be withdrawn; "
                    "a PM requirement is ruled out by the PM"
                )
            if target.get(rr.ROW_STATUS) != rr.STATUS_OPEN:
                raise MutateAbort(f"retract_row {retract_row} is already {target.get(rr.ROW_STATUS)}: only an open row can be withdrawn")
            if rr.claimants(target):
                raise MutateAbort(f"retract_row {retract_row} is claimed by {', '.join(rr.claimants(target))}: release the claim first")
            rows = [r for r in rows if str(r.get(rr.ROW_ID)) != retract_row]
        have = {str(r.get(rr.ROW_TEXT) or "").strip() for r in rows}
        pm_texts = {str(r.get(rr.ROW_TEXT) or "").strip() for r in rows if rr.pm_obligation(r.get(rr.ROW_ANCHOR))}
        live_revisions = {
            str(r.get(rr.ROW_TEXT) or "").strip(): str(r.get(rr.ROW_ID))
            for r in reversed(rows)
            if _origin(r.get(rr.ROW_ANCHOR))[0] == ORIGIN_REVISION
            and r.get(rr.ROW_STATUS) in (rr.STATUS_OPEN, rr.STATUS_PARTIAL, rr.STATUS_MET)
        }
        live_requirements = {
            str(r.get(rr.ROW_TEXT) or "").strip(): str(r.get(rr.ROW_ID))
            for r in reversed(rows)
            if _origin(r.get(rr.ROW_ANCHOR))[0] == ORIGIN_REQUIREMENT
            and r.get(rr.ROW_STATUS) in (rr.STATUS_OPEN, rr.STATUS_PARTIAL, rr.STATUS_MET)
        }
        for text, anchor in entries:
            t = text.strip()
            if reuse is not None and t in live_revisions and anchor.startswith(ORIGIN_REVISION + "@"):
                reuse["id"] = live_revisions[t]
                continue
            if reuse is not None and t in live_requirements and anchor.startswith(ORIGIN_REQUIREMENT + "@"):
                reuse["id"] = live_requirements[t]
                continue
            if reuse is not None and anchor == ORIGIN_PM_VERBATIMS and t in have:
                # `workflow.revise` origin pm: the PM's words already held become the PM-origin row
                # (a revision row of the same text is re-anchored), and that row is the one reported.
                held_row = next(r for r in rows if str(r.get(rr.ROW_TEXT) or "").strip() == t)
                held_origin, held_at = _origin(held_row.get(rr.ROW_ANCHOR))
                if held_origin == ORIGIN_REVISION:
                    reuse["at"] = held_at
                    held_row[rr.ROW_ANCHOR] = ORIGIN_PM_VERBATIMS
                reuse["id"] = str(held_row.get(rr.ROW_ID))
                continue
            if rr.pm_obligation(anchor):
                if t in pm_texts:
                    continue
                pm_texts.add(t)
            elif method_step.split_anchor(anchor)[0] == ORIGIN_RELAYED and t in have:
                continue
            if not t or ((rr.pm_obligation(anchor) or method_step.split_anchor(anchor)[0] == ORIGIN_RELAYED) and t in have):
                continue
            have.add(t)
            rows.append({
                rr.ROW_ID: _next_id(rows), rr.ROW_TEXT: t, rr.ROW_ANCHOR: anchor,
                rr.ROW_SURFACE: ROW_SURFACE, rr.ROW_STATUS: rr.STATUS_OPEN, rr.ROW_CLAIMED_BY: [],
            })
        if plan_rows and ledger_ids(rows) == ((), ()):
            used_ids = {str(r.get(rr.ROW_ID)) for r in rows}
            for pid, title in plan_rows:
                next_id = _next_id(rows, used_ids)
                used_ids.add(next_id)
                rows.append({
                    rr.ROW_ID: next_id, rr.ROW_TEXT: f"Plan row {pid}: {title}".strip(),
                    rr.ROW_ANCHOR: f"{PLAN_ROW_ANCHOR_PREFIX}{pid}",
                    rr.ROW_SURFACE: ROW_SURFACE, rr.ROW_STATUS: rr.STATUS_OPEN, rr.ROW_CLAIMED_BY: [],
                })
        if named:
            ruling = {
                rr.RULING_SOURCE: "pm", rr.RULING_QUOTE: str(withhold["verbatim"]),
                rr.RULING_REF: f"{REVISE_REF}:{withhold['run_id']}:{OUT_OF_SCOPE_REF}", rr.RULING_ON: _now()[:10],
            }
            for rid in dict.fromkeys(named):
                row = by_id[rid]
                if row.get(rr.ROW_STATUS) != rr.STATUS_DEFERRED:
                    row[rr.ROW_STATUS] = rr.STATUS_DEFERRED
                    row[rr.ROW_RULING] = dict(ruling)
        return rows

    unrelated = [{"turn": n, "reason": FOREIGN_TURN_REASON} for n in sorted(drop_turns)]
    return _mutate_register(root, sizing_rel, edit, unrelated=unrelated, snapshot=snapshot)


def render(ledger: Ledger, run_id: str, short: Optional[Mapping[str, tuple[str, str]]] = None) -> str:
    """The view text. `short` maps an item id to `(first line, Full text line)` standing for its words."""
    where = f"the requirement_register of {ledger.sizing_rel}" if ledger.sizing_rel else "this run (sizing not yet bound)"
    relayed = any(item.origin == ORIGIN_RELAYED for item in ledger.items)
    ask_clause = (
        "the ask (origin `relayed`: an EM's relay, not the PM's words; a `pm_verbatims` row outranks it)"
        if relayed else "the ask (origin `ask`: the PM's own words as submitted)"
    )
    lines = [
        f"# Requirements -- run {run_id}",
        "",
        f"Every row of {where} still to deliver: the PM's words, {ask_clause}, and each revision the EM "
        "(or a peer session, named in `from`) sent while the run was in flight, in the order they "
        "arrived. A revision governs over an earlier row it changes. A `requirement` row is a binding "
        "requirement a named sender sent: it holds the run, and it is not the PM's words.",
        "",
        "All of the PM's ask is mandatory (all_of_pm_ask): " + ("yes" if ledger.all_of_pm_ask else "no"),
        "",
    ]
    for item in ledger.items:
        default_origin = "design registry" if _is_design(item.anchor) else "source document"
        tag = ", ".join(p for p in (item.origin or default_origin, item.at, f"from {item.sender}" if item.sender else "") if p)
        if item.origin == ORIGIN_REQUIREMENT:
            tag += "; not the PM's words"
        lines.append(f"## {item.id} ({tag})")
        lines.append("")
        if short and item.id in short:
            first, pointer = short[item.id]
            lines += ["> " + first if first else ">", pointer]
        else:
            lines.extend("> " + ln if ln else ">" for ln in item.text.strip().splitlines())
        lines.append("")
    if ledger.withheld:
        lines.append("## Out of scope (ruled by a revision; not judged, carried open)")
        lines.append("")
        lines.extend(f"- {w['id']}: {w['reason']}" for w in ledger.withheld)
        lines.append("")
    return "\n".join(lines)


def _queued_ledger(dir_: Path, all_of: bool) -> Ledger:
    """The revisions waiting in the run's inbox as `Q<n>` items (no sizing bound, or no emit yet)."""
    return Ledger(
        tuple(
            Item(
                f"Q{n + 1}", e["text"].strip(),
                ORIGIN_REQUIREMENT if e.get("kind") == ORIGIN_REQUIREMENT else ORIGIN_REVISION, str(e.get("at") or ""),
                sender=" ".join(str(e.get("from") or "").split()),
            )
            for n, e in enumerate(_inbox(dir_))
        ),
        all_of,
    )


def _all_of_stamp() -> str:
    """Microsecond UTC stamp: a revise right after an emit must still order after it."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


_ALL_OF_LINKS = (RESUMED_FROM_FIELD, CHAIN_PARENT_FIELD, SUPERSEDES_FIELD, CONTINUED_BY_FIELD)
_NOTE_LINKS = (RESUMED_FROM_FIELD, CHAIN_PARENT_FIELD, SUPERSEDES_FIELD, PREDECESSOR_FIELD)


def _linked_runs(
    repo_root: Path, run_id: str, own: Mapping, keys: Sequence[str]
) -> list[tuple[str, Optional[dict]]]:
    """`(run id, run.json or None)` of the runs reachable from `own` over the `keys` link fields,
    nearest first, `CARRIED_HOP_CAP` hops, cycle-safe. An unrecorded run (no run.json) is listed
    with None and not followed."""
    found: list[tuple[str, Optional[dict]]] = []
    seen = {run_id}
    frontier = [own]
    for _ in range(CARRIED_HOP_CAP):
        nxt = []
        for rec in frontier:
            for key in keys:
                pid = rec.get(key)
                if isinstance(pid, str) and safe_id(pid) and pid not in seen:
                    seen.add(pid)
                    prior = read_run(run_dir(repo_root, pid))
                    found.append((pid, prior))
                    if prior is not None:
                        nxt.append(prior)
        if not nxt:
            break
        frontier = nxt
    return found


def _predecessors(repo_root: Path, run_id: str, own: Mapping) -> list[tuple[str, dict]]:
    """`(run id, run.json)` of the runs linked to `own` (`CHAIN_PARENT_FIELD`, `RESUMED_FROM_FIELD`,
    `SUPERSEDES_FIELD` and the successor a chain parent records, `CARRIED_HOP_CAP` hops,
    cycle-safe, run.json reads only); an unrecorded run is skipped."""
    return [(pid, rec) for pid, rec in _linked_runs(repo_root, run_id, own, _ALL_OF_LINKS) if rec is not None]


def lineage_all_of(repo_root: Path, run_id: str, own: Mapping) -> tuple[bool, str]:
    """`(all_of_pm_ask, at)` this run reads: one value across the run and its predecessors. The
    latest `ALL_OF_AT_FIELD` stamp wins, the run's own record on a tie, so an explicit true or false
    on either side is never undone by the other's stale copy. Records with no stamp (written before
    stamping) never override a stamped one and, none stamped, true on any wins."""
    records = [own, *(rec for _, rec in _predecessors(repo_root, run_id, own))]
    return _latest_all_of(records)


def _latest_all_of(records: Sequence[Mapping]) -> tuple[bool, str]:
    """`lineage_all_of`'s decision over `records`, the run's own first."""
    stamped = [r for r in records if isinstance(r.get(ALL_OF_AT_FIELD), str) and r[ALL_OF_AT_FIELD]]
    if not stamped:
        return any(bool(r.get("all_of_pm_ask")) for r in records), ""
    latest = max(r[ALL_OF_AT_FIELD] for r in stamped)
    winner = next(r for r in stamped if r[ALL_OF_AT_FIELD] == latest)
    return bool(winner.get("all_of_pm_ask")), latest


def read_ledger(repo_root: Path, dir_: Path, *, register_rows: Optional[Sequence[Mapping]] = None) -> Optional[Ledger]:
    """The run's requirements, or None when the run was emitted without a ledger. Before the
    sizing is bound, the queued revisions are the only items. LedgerRefused when the bound
    sizing is unreadable. `register_rows` are the rows a register write in this call just left
    on disk: the ledger is built from them and the sizing is neither re-read nor re-parsed.
    `all_of_pm_ask` is `lineage_all_of` of the run, true whenever a `pm_verbatims` row is held."""
    run = read_run(dir_)
    if run is None:
        return None
    all_of = lineage_all_of(repo_root, Path(dir_).name, run)[0]
    own_id = Path(dir_).name
    sizing_rel = run.get("sizing_rel") if isinstance(run.get("sizing_rel"), str) else None
    if not sizing_rel:
        return dataclasses.replace(_queued_ledger(dir_, all_of), run_id=own_id)
    if register_rows is not None:
        return dataclasses.replace(_ledger_of(register_rows, all_of, sizing_rel), run_id=own_id)
    try:
        text = _sizing_path(repo_root, sizing_rel).read_text(encoding="utf-8")
    except OSError as exc:
        raise LedgerRefused(f"cannot read sizing {sizing_rel}: {exc}") from exc
    register = rr.read_register(text)
    return dataclasses.replace(
        _ledger_of(register.rows if register is not None else [], all_of, sizing_rel), run_id=own_id,
    )


RULINGS_HEADING = "## Accepted PM rulings (applicable)"
RULINGS_CLOSER = (
    "Already ruled: do not defer these. An unruled question goes to coordinator:apm by name."
)
RULINGS_QUERY = "coordinator-invoke rulings.search '{\"scope\":[\"<topic>\"]}'"
_RULING_TOKEN = re.compile(r"[a-z0-9][a-z0-9_./*-]{2,}")
_RULING_TOKEN_CAP = 400


def _ruling_tokens(repo_root: Path, ledger: Ledger) -> list[str]:
    """Scope tokens for `rulings.search`: lowercase words of the bound sizing's `intent` and of
    every ledger item's `source_text`, de-duplicated, capped."""
    texts = [i.text for i in ledger.items]
    if ledger.sizing_rel:
        try:
            doc = _yaml_safe_load(_sizing_path(repo_root, ledger.sizing_rel).read_text(encoding="utf-8"))
        except (OSError, LedgerRefused, ValueError):
            doc = None
        intent = doc.get("intent") if isinstance(doc, Mapping) else None
        if isinstance(intent, str):
            texts.append(intent)
    seen: dict[str, None] = {}
    for text in texts:
        for tok in _RULING_TOKEN.findall(text.lower()):
            seen.setdefault(tok.rstrip(".,"), None)
    return list(seen)[:_RULING_TOKEN_CAP]


RULINGS_VERBATIM_MONTHS = 2
RULINGS_OLDER_NOTE = " (verbatims older than two months are not counted; rulings.search covers them)"
RULINGS_UNREADABLE = "rulings register unreadable"
_RULING_SPLIT = re.compile(r"[^a-z0-9]+")
_RULING_STOP = frozenset(
    "the and for not with without that this from are was but any all can has have its into "
    "only one may use used new add per via when then than also out off own".split()
)
_RULING_SUFFIXES = ("ing", "ed", "es", "s")
_RULING_UNREADABLE_CAP = 5
_RULING_TOPIC_CAP = 12


def _ruling_norm(token: str) -> str:
    """Lowercase, suffix-stripped form of a word, so 'licensing' and 'licence' share a stem."""
    for suf in _RULING_SUFFIXES:
        if len(token) > len(suf) + 3 and token.endswith(suf):
            token = token[: -len(suf)]
            break
    return token[:-1] if len(token) > 4 and token.endswith("e") else token


def _ruling_words(tokens: Sequence[str]) -> set[str]:
    out: set[str] = set()
    for tok in tokens:
        for w in _RULING_SPLIT.split(tok.lower()):
            if len(w) >= 3 and w not in _RULING_STOP and not w.isdigit():
                out.add(_ruling_norm(w))
    return out


def _scope_overlaps(scope: Sequence[str], run_tokens: Sequence[str], run_words: set[str]) -> bool:
    """True when a ruling scope token equals/globs a run token, or shares a normalised word."""
    from coordinator_core.rulings.contract import scope_token_match

    return scope_token_match(scope, run_tokens) or bool(_ruling_words(scope) & run_words)


def _rulings_section(repo_root: Path, ledger: Ledger) -> list[str]:
    """The `RULINGS_HEADING` lines for accepted rulings whose scope overlaps the run's words by
    normalised token (in-process, no spawn). A load or match failure, or an unreadable register
    file, renders a `rulings register unreadable: <reason>` line; empty only when nothing matched
    and nothing failed."""
    tokens = _ruling_tokens(repo_root, ledger)
    if not tokens:
        return []
    from coordinator_core.lifecycle import main_worktree_root
    from coordinator_core.rulings import store
    from coordinator_core.rulings.contract import STATUS_ACCEPTED

    problems: list[str] = []
    matches: list = []
    older = False
    older_only: list = []
    try:
        root = Path(main_worktree_root(repo_root))
        months = [p for p in (root / store.VERBATIM_DIR).glob("*.jsonl") if p.stem[:1].isdigit()]
        older = len(months) > RULINGS_VERBATIM_MONTHS
        rulings, bad = store.scan(root, verbatim_months=RULINGS_VERBATIM_MONTHS)
        problems = [f"{b['id']}: {b['reason']}" for b in bad]
        words = _ruling_words(tokens)
        def overlapping(found: list) -> list:
            return [r for r in found if r.status == STATUS_ACCEPTED and _scope_overlaps(r.scope, tokens, words)]

        matches = overlapping(rulings)
        older_only = overlapping(store.scan(root)[0]) if older and not matches else []
    except Exception as exc:  # a register failure is shown, never rendered as "no rulings"
        problems = [f"{type(exc).__name__}: {exc}"]
    if not matches and not problems and not older_only:
        return []
    lines = [RULINGS_HEADING, ""]
    if matches:
        note = RULINGS_OLDER_NOTE if older else ""
        lines.append(f"{len(matches)} accepted rulings overlap this run: {RULINGS_QUERY}{note}")
        # rulings.search matches a scope exactly or by glob, not by the word stems matched here.
        topics = sorted({s for r in matches for s in r.scope if _scope_overlaps([s], tokens, words)})
        lines.append(f"Topics to query: {', '.join(topics[:_RULING_TOPIC_CAP])}")
    if older_only:
        topics = sorted({s for r in older_only for s in r.scope if _scope_overlaps([s], tokens, words)})
        lines.append(f"0 recent rulings overlap this run: {RULINGS_QUERY}{RULINGS_OLDER_NOTE}")
        lines.append(f"Topics to query: {', '.join(topics[:_RULING_TOPIC_CAP])}")
    for reason in problems[:_RULING_UNREADABLE_CAP]:
        lines.append(f"{RULINGS_UNREADABLE}: {reason}")
    if len(problems) > _RULING_UNREADABLE_CAP:
        lines.append(f"{RULINGS_UNREADABLE}: +{len(problems) - _RULING_UNREADABLE_CAP} more")
    if matches:
        lines += ["", RULINGS_CLOSER]
    lines.append("")
    return lines


def _adopt_all_of(repo_root: Path, dir_: Path, run_id: str, value: bool) -> None:
    """Make the run's own run.json read `value` (the ledger's flag) and the lineage's stamp, so the
    file never disagrees with the requirements.md rendered from it."""
    run = read_run(dir_)
    if run is None:
        return
    at = lineage_all_of(repo_root, run_id, run)[1]
    if bool(run.get("all_of_pm_ask")) != value or (at and run.get(ALL_OF_AT_FIELD) != at):
        _write_run(dir_, {**run, "all_of_pm_ask": value, **({ALL_OF_AT_FIELD: at} if at else {})})


def _write_view(
    repo_root: Path, dir_: Path, run_id: str, register_rows: Optional[Sequence[Mapping]] = None
) -> Optional[Ledger]:
    from coordinator_core.atomic_replace import atomic_write_bytes

    try:
        ledger = read_ledger(repo_root, dir_, register_rows=register_rows)
    except LedgerRefused:
        # The view is advisory; terminal_commit._ledger_gate refuses the unreadable sizing.
        return None
    if ledger is not None:
        _adopt_all_of(repo_root, dir_, run_id, ledger.all_of_pm_ask)
        if _view_is_shell(dir_):
            _append_after_shell(repo_root, dir_, run_id, ledger)
            return ledger
        body = _view_body(repo_root, dir_, run_id, ledger)
        atomic_write_bytes(dir_ / LEDGER_VIEW_FILE, body.encode("utf-8"), preserve_mode=False)
    return ledger


def _view_is_shell(dir_: Path) -> bool:
    from coordinator_core.distill.run_shell import is_shell

    try:
        with open(Path(dir_) / LEDGER_VIEW_FILE, "rb") as fh:
            return is_shell(fh.read(128))
    except OSError:
        return False


def _append_after_shell(repo_root: Path, dir_: Path, run_id: str, ledger: Ledger) -> None:
    """Keep the shell and put under it the revisions, requirements and notes sent since it was written."""
    from coordinator_core.atomic_replace import atomic_write_bytes
    from coordinator_core.ops.dispatch_emit import run_notes

    path = Path(dir_) / LEDGER_VIEW_FILE
    old = path.read_text(encoding="utf-8")
    shell = re.split(r"\n## ", old, maxsplit=1)[0].rstrip("\n") + "\n"
    stamp = re.search(r"^- shelled: (\S+)$", shell, re.MULTILINE)
    since = stamp.group(1) if stamp else ""
    origins = (ORIGIN_REVISION, ORIGIN_REQUIREMENT, ORIGIN_PM_VERBATIMS)
    blocks = []
    for item in ledger.items:
        if item.origin in origins and (not since or not item.at or item.at >= since):
            quoted = "\n".join("> " + ln if ln else ">" for ln in item.text.strip().splitlines())
            blocks.append(f"## {item.id} ({item.origin}, {item.at})\n\n{quoted}\n")
    notes = [e for e in carried_notes(repo_root, run_id) if not since or str(e.get("at") or "") >= since]
    section = run_notes.render_section(notes)
    if section:
        blocks.append("\n".join(section).rstrip("\n") + "\n")
    body = "\n".join([shell, *blocks])
    if body != old:
        atomic_write_bytes(path, body.encode("utf-8"), preserve_mode=False)


def _revision_rows(repo_root: Path, dir_: Path, run_id: str, ledger: Optional[Ledger]) -> list[dict]:
    """The `{id, text}` revision rows a stage quotes for this run and the runs it links to, picked as
    `ask_compose._revise_register_rows` picks them."""
    by_text: dict[str, dict] = {}
    priors = [pid for pid, _ in _linked_runs(repo_root, run_id, read_run(dir_) or {}, _NOTE_LINKS)]
    for source in (*reversed(priors), None):
        found = ledger
        if source is not None:
            try:
                source_dir = run_dir(repo_root, source)
                found = read_ledger(repo_root, source_dir)
                if found is None and (source_dir / INBOX_FILE).is_file():
                    found = _queued_ledger(source_dir, False)
            except (LedgerRefused, OSError, ValueError):
                continue
        for item in found.items if found else ():
            if item.origin == ORIGIN_REVISION:
                by_text[item.text.strip()] = {"id": item.id, "text": item.text}
    return list(by_text.values())


def _whole_loads(
    repo_root: Path, dir_: Path, run_id: str, ledger: Optional[Ledger], notes: list[dict]
) -> list[tuple[str, int]]:
    """`(file, bytes)` of every ask record a run loads whole, the two staged revise prompts included."""
    from coordinator_core.ops.dispatch_emit import run_notes

    out = []
    for name in _WHOLE_ASK_FILES:
        try:
            out.append((name, (Path(dir_) / name).stat().st_size))
        except OSError:
            continue
    out.append(("prompts/revise-notes.md", len(run_notes.brief_block(notes).encode("utf-8"))))
    rows = _revision_rows(repo_root, dir_, run_id, ledger)
    out.append(("prompts/revise-requirements.md", len(run_notes.checklist_block([], rows).encode("utf-8"))))
    return [(name, size) for name, size in out if size]


def _view_limit(whole: int) -> int:
    return max(0, min(LEDGER_VIEW_MAX_BYTES, ASK_LOAD_MAX_BYTES - whole))


def _overrun_line(loads: Sequence[tuple[str, int]], view_bytes: int) -> Optional[str]:
    total = sum(size for _, size in loads) + view_bytes
    if total > ASK_LOAD_MAX_BYTES:
        named = ", ".join(f"{name} {size}" for name, size in (*loads, (LEDGER_VIEW_FILE, view_bytes)) if size)
        return f"ask records load {total} bytes, over {ASK_LOAD_MAX_BYTES}: {named}"
    if view_bytes > LEDGER_VIEW_MAX_BYTES:
        return (
            f"requirements view is {view_bytes} bytes, over {LEDGER_VIEW_MAX_BYTES}: "
            f"{LEDGER_VIEW_FILE} {view_bytes}"
        )
    return None


def ask_load_overrun(repo_root: Path, run_id: str) -> Optional[str]:
    """The report of what run `run_id` loads from its ask records when that passes a limit, else None."""
    try:
        dir_ = run_dir(repo_root, run_id)
    except LedgerRefused:
        return None
    try:
        ledger = read_ledger(repo_root, dir_)
    except LedgerRefused:
        ledger = None
    try:
        view_bytes = (dir_ / LEDGER_VIEW_FILE).stat().st_size
    except OSError:
        view_bytes = 0
    loads = _whole_loads(repo_root, dir_, run_id, ledger, carried_notes(repo_root, run_id))
    return _overrun_line(loads, view_bytes)


def _first_line(text: str, chars: int) -> str:
    return next((line.strip() for line in text.splitlines() if line.strip()), "")[:chars]


def _row_file(repo_root: Path, run_id: str, ledger: Ledger) -> str:
    """The repo-relative file holding a row's whole text."""
    if not ledger.sizing_rel:
        return f"{RECORD_DIR_ROOT}/{run_id}/{INBOX_FILE}"
    try:
        return _sizing_path(repo_root, ledger.sizing_rel).relative_to(Path(repo_root).resolve()).as_posix()
    except (LedgerRefused, ValueError):
        return ledger.sizing_rel.replace("\\", "/")


def _view_body(repo_root: Path, dir_: Path, run_id: str, ledger: Ledger) -> str:
    """The whole view, items shortened one at a time until it fits the run's limit."""
    from coordinator_core.ops.dispatch_emit import run_notes

    notes = carried_notes(repo_root, run_id)
    rulings = _rulings_section(repo_root, ledger)
    loads = _whole_loads(repo_root, dir_, run_id, ledger, notes)
    whole = sum(size for _, size in loads)
    forced = whole >= ASK_LOAD_MAX_BYTES
    limit = LEDGER_VIEW_MAX_BYTES if forced else _view_limit(whole)

    live = run_notes.live(notes)
    row_file = _row_file(repo_root, run_id, ledger)
    note_file = {(e["run"], e["id"]): f"{RECORD_DIR_ROOT}/{e['run']}/{NOTES_FILE}" for e in live}
    short_rows: dict[str, tuple[str, str]] = {}
    short_notes: set[tuple[str, str]] = set()
    cut_notes: set[tuple[str, str]] = set()
    listed: list[tuple[str, str]] = []

    def compose(overrun: Optional[str] = None) -> str:
        body = render(ledger, run_id, short_rows)
        shown, pointers = [], {}
        for e in notes:
            key = (e["run"], e["id"])
            if e.get("retracted") is None and key in listed:
                continue
            if e.get("retracted") is None and key in short_notes:
                origin = (
                    f" (from {e['origin_run']} {e['origin_id']})"
                    if e.get("origin_run") and e.get("origin_id") else ""
                )
                pointers[f"{e['run']} {e['id']}{origin} at {e['at']}:"] = (
                    f"{FULL_TEXT_PREFIX}{note_file[key]} {e['id']}"
                )
                chars = _CUT_FIRST_CHARS if key in cut_notes else _SHORT_FIRST_CHARS
                e = {**e, "note": _first_line(e["note"], chars)}
            shown.append(e)
        section = run_notes.render_section(shown)
        for head, pointer in pointers.items():
            section.insert(section.index(head) + 3, pointer)
        if listed:
            by_file: dict[str, list[str]] = {}
            for key in listed:
                by_file.setdefault(note_file[key], []).append(key[1])
            lines = [f"{FULL_TEXT_PREFIX}{file} {', '.join(ids)}" for file, ids in by_file.items()]
            section = section or [run_notes.VIEW_HEADING, ""]
            section[2:2] = [
                f"{len(listed)} binding notes do not fit here and their words are NOT in this view. Each still "
                "binds: read every one below before acting.",
                *lines, "",
            ]
        if section:
            body = body.rstrip("\n") + "\n\n" + "\n".join(section)
        if rulings:
            body = body.rstrip("\n") + "\n\n" + "\n".join(rulings)
        top = [
            overrun,
            "The text below does not fit its limit. A shortened note or row is still binding in full, and "
            "its first line is not the whole instruction: read its Full text before acting.",
        ] if overrun else []
        count = len(short_rows) + len(short_notes | set(listed))
        if count:
            top.append(
                f"{count} items are shortened here; a stage acting on one, or judging it, reads its full text first."
            )
        if top:
            title, _, rest = body.partition("\n")
            body = "\n".join([title, "", *top, rest])
        return body

    def size(text: str) -> int:
        return len(text.encode("utf-8"))

    def shortens(text: str, first: str, pointer: str) -> bool:
        if forced:
            return text.strip() != first
        quoted = sum(size(line) + 3 for line in text.strip().splitlines())
        return quoted > size(first) + size(pointer) + 4

    def shorten_steps() -> Iterator[Callable[[], None]]:
        for e in live:
            key = (e["run"], e["id"])
            first = _first_line(e["note"], _SHORT_FIRST_CHARS)
            if shortens(e["note"], first, f"{FULL_TEXT_PREFIX}{note_file[key]} {e['id']}"):
                yield lambda key=key: short_notes.add(key)
        for item in sorted(ledger.items, key=lambda i: size(i.text), reverse=True):
            first = _first_line(item.text, _SHORT_FIRST_CHARS)
            pointer = f"{FULL_TEXT_PREFIX}{row_file} {item.id}"
            if shortens(item.text, first, pointer):
                yield lambda i=item.id, pair=(first, pointer): short_rows.__setitem__(i, pair)

    def harder_steps() -> Iterator[Callable[[], None]]:
        for e in live:
            yield lambda key=(e["run"], e["id"]): cut_notes.add(key)
        for item_id, (first, pointer) in sorted(short_rows.items(), key=lambda kv: size(kv[1][0]), reverse=True):
            if len(first) > _CUT_FIRST_CHARS:
                yield lambda i=item_id, pair=(first[:_CUT_FIRST_CHARS], pointer): short_rows.__setitem__(i, pair)
        for e in live:
            yield lambda key=(e["run"], e["id"]): listed.append(key)

    def reported() -> str:
        """`compose` with its overrun line, the line's own bytes counted in the size it states."""
        body, line = compose(), None
        for _ in range(3):
            stated = _overrun_line(loads, size(body))
            if stated == line:
                break
            body, line = compose(stated), stated
        return body

    if forced:
        # Every note and row goes to its first line before the view's own limit is asked about.
        for step in shorten_steps():
            step()
        pending = harder_steps()
    else:
        pending = itertools.chain(shorten_steps(), harder_steps())
    body = reported()
    while size(body) > limit:
        step = next(pending, None)
        if step is None:
            break
        step()
        body = reported()
    return body


def _valid_family(family: object) -> Optional[str]:
    from coordinator_core.ops.workflow_fire.backends import BACKENDS

    return family if isinstance(family, str) and family in BACKENDS else None


def recorded_em_family(repo_root: Path, run_id: Optional[str]) -> Optional[str]:
    """The `em_family` run `run_id`'s run.json records, else None (an unsafe id, a missing record or a family outside BACKENDS read as None)."""
    if not run_id or not safe_id(run_id):
        return None
    return _valid_family((read_run(run_dir(repo_root, run_id)) or {}).get(EM_FAMILY_FIELD))


class RoutingUnresolved(ValueError):
    code = "routing-unresolved"


def verified_route(run: dict) -> Optional[dict]:
    """Read versioned routing authority from a run record."""
    if VERIFIED_EM_ROUTE not in run:
        return None
    route = run[VERIFIED_EM_ROUTE]
    if (not isinstance(route, dict) or type(route.get("version")) is not int or route["version"] != 1
            or not isinstance(route.get("session_id"), str) or not route["session_id"].strip()
            or not _valid_family(route.get("provider"))
            or run.get(EM_FAMILY_FIELD) not in (None, route["provider"])):
        raise RoutingUnresolved("The run has invalid authenticated routing provenance.")
    worker = route.get("worker_provider", route["provider"])
    if not _valid_family(worker):
        raise RoutingUnresolved("The run has an invalid worker provider.")
    result = {key: route[key] for key in ("version", "session_id", "provider")}
    if worker != route["provider"]:
        result["worker_provider"] = worker
    return result


def route_backend(route: dict) -> str:
    return route.get("worker_provider", route["provider"])


def route_from_lineage(repo_root: Path, *run_ids: Optional[str]) -> Optional[dict]:
    """Follow recorded continuation links to the nearest verified routes and require agreement."""
    pending = list(run_ids)
    seen = set()
    route = None
    while pending:
        run_id = pending.pop()
        if not isinstance(run_id, str) or not safe_id(run_id) or run_id in seen:
            continue
        if len(seen) == 32:
            raise RoutingUnresolved("Authenticated route lineage exceeds the lookup limit.")
        seen.add(run_id)
        run = read_run(run_dir(repo_root, run_id)) or {}
        candidate = verified_route(run)
        if candidate is None:
            pending.extend(run.get(key) for key in (
                PREDECESSOR_FIELD, CHAIN_PARENT_FIELD, RESUMED_FROM_FIELD, SUPERSEDES_FIELD,
            ))
        elif route is None or candidate == route:
            route = candidate
        else:
            raise RoutingUnresolved("Continuation records disagree on the authenticated EM route.")
    return route


def bind_verified_route(repo_root: Path, run_id: str, route: dict, *,
                        updates: Optional[dict] = None) -> None:
    """Conditionally publish route and continuation metadata in one run-record replacement."""
    from coordinator_core.locked_write import held_lock

    directory = run_dir(repo_root, run_id)
    candidate = verified_route({VERIFIED_EM_ROUTE: route})
    with held_lock(directory / RUN_FILE, timeout=0.1):
        prior = read_run(directory) or {}
        recorded = verified_route(prior)
        if recorded is not None and recorded != candidate:
            raise RoutingUnresolved(f"Run {run_id} is already bound to a different authenticated EM route.")
        changes = {**(updates or {}), VERIFIED_EM_ROUTE: candidate, EM_FAMILY_FIELD: candidate["provider"]}
        if any(prior.get(key) != value for key, value in changes.items()):
            _replace_run(directory, {**prior, **changes})


def recorded_route_owner(repo_root: Path, run_id: str, route: Optional[dict] = None) -> Optional[str]:
    from coordinator_core.ops.dispatch_emit.ask_contract import SUBMITTER_FIELD, read_run_stage
    from coordinator_core.ops.dispatch_emit.halted_run import recorded_emitter

    if route is not None:
        return route["session_id"]
    stage = read_run_stage(repo_root, run_id) or {}
    owner = recorded_emitter(repo_root, run_id) or stage.get(SUBMITTER_FIELD) or stage.get("session_id")
    return owner if isinstance(owner, str) and owner else None


def route_takeover_available(repo_root: Path, run_id: str) -> bool:
    """Receipt hint only. workflow.fire verifies actor, repository and liveness before rebinding."""
    from coordinator_core.session.liveness import session_live

    owner = recorded_route_owner(repo_root, run_id, route_from_lineage(repo_root, run_id))
    return owner is None or not session_live(owner)


def _takeover_recorded_to(repo_root: Path, run_id: str, owner: Optional[str], session: object) -> bool:
    """True when the run's takeover log holds a row handing the run from `owner` to `session`."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.resume_gate import TAKEOVER_LOG

    if not owner or not isinstance(session, str) or not session:
        return False
    try:
        lines = (record_dir(repo_root, run_id) / TAKEOVER_LOG).read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("from_session") == owner and row.get("to_session") == session:
            return True
    return False


def recover_verified_route(repo_root: Path, run_id: str, authenticated: Optional[dict]) -> dict:
    """Recover an issued run from verified lineage or the authenticated legacy owner."""
    route = route_from_lineage(repo_root, run_id)
    if authenticated is not None and (route is None or route["provider"] == authenticated.get("provider")):
        caller = authenticated.get("session_id")
        owner = recorded_route_owner(repo_root, run_id, route)
        if route is None and owner == caller:
            route = authenticated
        elif owner is None or (owner != caller and _takeover_recorded_to(repo_root, run_id, owner, caller)):
            # invariant: a takeover row, or a run whose records name no owner (evicted run dir), only nominates the
            # caller; take_over_verified_route re-checks owner and driver liveness. A stale route naming the owner the
            # row hands over from is replaced the same way, within one provider
            route = take_over_verified_route(repo_root, run_id, authenticated)
    if route is None or (authenticated is not None and any(
        route[key] != authenticated.get(key) for key in ("session_id", "provider")
    )):
        raise RoutingUnresolved(route_refusal(repo_root, run_id, route))
    bind_verified_route(repo_root, run_id, route)
    return route


def route_refusal(repo_root: Path, run_id: str, route: Optional[dict] = None) -> str:
    from coordinator_core.session.liveness import session_live

    owner = recorded_route_owner(repo_root, run_id, route)
    if owner and session_live(owner):
        return f"Run {run_id} belongs to live EM session {owner}."
    return (
        f"Run {run_id} has no matching authenticated route. From a registered EM in this repo, call workflow.fire on it "
        "with takeover: true; an engine-ask takeover does not rebind the route."
    )


def take_over_verified_route(repo_root: Path, run_id: str, authenticated: dict) -> dict:
    """Rebind an issued run after the caller's takeover authority has been verified."""
    from coordinator_core.locked_write import held_lock
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage
    from coordinator_core.ops.dispatch_emit.halted_run import fire_live
    from coordinator_core.warm.live_runs import run_owner_holds
    from coordinator_core.session.liveness import session_live

    directory = run_dir(repo_root, run_id)
    candidate = verified_route({VERIFIED_EM_ROUTE: authenticated})
    with held_lock(directory / RUN_FILE, timeout=0.1):
        record = read_run(directory) or {}
        stage = read_run_stage(repo_root, run_id) or {}
        if stage.get("stage") in ("landed", "withdrawn"):
            raise RoutingUnresolved(f"Run {run_id} is already {stage['stage']}.")
        route = route_from_lineage(repo_root, run_id)
        if route is not None and route["session_id"] == candidate["session_id"]:
            if route["provider"] != candidate["provider"]:
                raise RoutingUnresolved(f"Run {run_id}'s owner is bound to a different provider.")
            if verified_route(record) is None:
                _replace_run(directory, {**record, VERIFIED_EM_ROUTE: route, EM_FAMILY_FIELD: route["provider"]})
            return route
        owner = recorded_route_owner(repo_root, run_id, route)
        if owner and owner != candidate["session_id"] and session_live(owner):
            raise RoutingUnresolved(f"Run {run_id}'s previous owner {owner} is live.")
        driver = stage.get("session_id")
        if (isinstance(driver, str) and driver not in (owner, candidate["session_id"])
                and session_live(driver)) or fire_live(repo_root, run_id) or (
                    not owner and driver != candidate["session_id"] and run_owner_holds(repo_root, run_id)
                ):
            raise RoutingUnresolved(f"Run {run_id} still has a live driver.")
        previous = route or {"session_id": owner or "unknown", "provider": _valid_family(record.get(EM_FAMILY_FIELD))}
        _replace_run(directory, {
            **record, VERIFIED_EM_ROUTE: candidate, EM_FAMILY_FIELD: candidate["provider"],
            "previous_em_route": previous,
        })
        return candidate


def recover_chained_route(repo_root: Path, run_id: str) -> dict:
    """An unfired child follows a documented takeover of its parent."""
    record = read_run(run_dir(repo_root, run_id)) or {}
    parent = record.get(CHAIN_PARENT_FIELD)
    if isinstance(parent, str) and safe_id(parent):
        record_parent = read_run(run_dir(repo_root, parent)) or {}
        parent_route = verified_route(record_parent)
        child_route = verified_route(record)
        previous = record_parent.get("previous_em_route")
        if (parent_route and child_route and child_route != parent_route and isinstance(previous, dict)
                and previous.get("session_id") == child_route["session_id"]):
            return take_over_verified_route(repo_root, run_id, parent_route)
    return recover_verified_route(repo_root, run_id, None)


def record_em_family(repo_root: Path, run_id: str, family: Optional[str]) -> bool:
    """Record `family` as run `run_id`'s `em_family` unless it already records one; True when written.

    Called only with the authenticated submit's resolution; `dispatch.emit` has no parameter that sets it."""
    fam = _valid_family(family)
    if fam is None or not safe_id(run_id):
        return False
    dir_ = run_dir(repo_root, run_id)
    run = read_run(dir_)
    if run is None or _valid_family(run.get(EM_FAMILY_FIELD)) is not None:
        return False
    _write_run(dir_, {**run, EM_FAMILY_FIELD: fam})
    return True


def _seed_successors(held: dict) -> dict:
    """`{SUCCESSORS_FIELD: [...]}` carrying a pre-pointer run's lone `continued_by` child, so a second child's
    overwrite of `continued_by` keeps the first; empty when the run already lists successors or names none."""
    named, lone = held.get(SUCCESSORS_FIELD), held.get(CONTINUED_BY_FIELD)
    if isinstance(named, list) or not isinstance(lone, str) or not lone:
        return {}
    return {SUCCESSORS_FIELD: [lone]}


def _record_successor(root: Path, parent: str, child: str) -> None:
    """Append `child` to the recorded run `parent`'s `SUCCESSORS_FIELD` when absent, keeping a lone `continued_by`
    child (`_seed_successors`); nothing for an unsafe id, a self link or a parent with no run.json."""
    if not (safe_id(parent) and safe_id(child)) or parent == child:
        return
    parent_dir = run_dir(root, parent)
    held = read_run(parent_dir)
    if held is None:
        return
    named = held.get(SUCCESSORS_FIELD)
    names = list(named) if isinstance(named, list) else _seed_successors(held).get(SUCCESSORS_FIELD, [])
    if child not in names:
        _write_run(parent_dir, {**held, SUCCESSORS_FIELD: [*names, child]})


def start(
    repo_root: Path, run_id: str, *, all_of_pm_ask: bool = False, resumed_from: Optional[str] = None,
    session_id: Optional[str] = None, chain_parent: Optional[str] = None, supersedes: Optional[str] = None,
    em_family: Optional[str] = None, verified_em_route: Optional[dict] = None, falsifier_step: bool = False,
    request_generation: Optional[str] = None,
) -> Path:
    """Make the run ledger-bearing (emit time). Returns the run dir. `resumed_from` names the halted
    run this one resumes; omitted, a rebound run keeps the link its run.json already carries.
    `chain_parent` names the ask run this one continues; `supersedes` the walled or halted run this
    fresh id replaces (its all_of_pm_ask and notes are read through the link). `all_of_pm_ask` true is an explicit set
    stamped now; the run otherwise reads its lineage's value (`lineage_all_of`).
    `session_id` is the submitting caller, recorded on the minted stage (`write_run_stage_at`).

    Raises `HandoverPending` before writing anything while a publish handover is pending."""
    from coordinator_core.warm import breadcrumb

    remaining = breadcrumb.handover_pending_remaining_secs()
    if remaining > 0.0:
        raise HandoverPending(remaining)
    dir_ = run_dir(repo_root, run_id)
    prior = read_run(dir_) or {}
    data = {"sizing_rel": prior.get("sizing_rel")}
    for key in (SIZING_STAMP_FIELD, EARLIER_SIZINGS_FIELD, ALL_OF_AT_FIELD):
        if key in prior:
            data[key] = prior[key]
    if chain_parent is not None:
        if not safe_id(chain_parent) or chain_parent == run_id:
            raise LedgerRefused(f"chain_parent {chain_parent!r} is not a safe run id distinct from {run_id!r}")
        data[CHAIN_PARENT_FIELD] = chain_parent
    elif isinstance(prior.get(CHAIN_PARENT_FIELD), str):
        data[CHAIN_PARENT_FIELD] = prior[CHAIN_PARENT_FIELD]
    if resumed_from is not None:
        if not safe_id(resumed_from) or resumed_from == run_id:
            raise LedgerRefused(f"resumed_from {resumed_from!r} is not a safe run id distinct from {run_id!r}")
        data[RESUMED_FROM_FIELD] = resumed_from
    elif isinstance(prior.get(RESUMED_FROM_FIELD), str):
        data[RESUMED_FROM_FIELD] = prior[RESUMED_FROM_FIELD]
    if supersedes is not None:
        if not safe_id(supersedes) or supersedes == run_id:
            raise LedgerRefused(f"supersedes {supersedes!r} is not a safe run id distinct from {run_id!r}")
        data[SUPERSEDES_FIELD] = supersedes
    elif isinstance(prior.get(SUPERSEDES_FIELD), str):
        data[SUPERSEDES_FIELD] = prior[SUPERSEDES_FIELD]
    if isinstance(prior.get(PREDECESSOR_FIELD), str):
        data[PREDECESSOR_FIELD] = prior[PREDECESSOR_FIELD]
    if falsifier_step or prior.get(FALSIFIER_STEP_FIELD) is True:
        data[FALSIFIER_STEP_FIELD] = True
    kept_family = _valid_family(prior.get(EM_FAMILY_FIELD)) or _valid_family(em_family)
    if kept_family is not None:
        data[EM_FAMILY_FIELD] = kept_family
    if isinstance(prior.get(SUCCESSORS_FIELD), list):
        data[SUCCESSORS_FIELD] = prior[SUCCESSORS_FIELD]
    own = {**data, "all_of_pm_ask": bool(prior.get("all_of_pm_ask"))}
    if all_of_pm_ask:
        own["all_of_pm_ask"], own[ALL_OF_AT_FIELD] = True, _all_of_stamp()
    if CONTINUED_BY_FIELD in prior:
        own[CONTINUED_BY_FIELD] = data[CONTINUED_BY_FIELD] = prior[CONTINUED_BY_FIELD]
    data["all_of_pm_ask"], at = lineage_all_of(repo_root, run_id, own)
    if at:
        data[ALL_OF_AT_FIELD] = at
    if verified_em_route is not None:
        data.update({VERIFIED_EM_ROUTE: verified_em_route, EM_FAMILY_FIELD: verified_em_route.get("provider")})
    route = verified_route(prior) or verified_route(data)
    if route is not None:
        inherited = prior.get("request_generation")
        if inherited is None and request_generation is None:
            predecessors = [data.get(key) for key in (RESUMED_FROM_FIELD, CHAIN_PARENT_FIELD, SUPERSEDES_FIELD)]
            for predecessor in predecessors:
                if isinstance(predecessor, str) and safe_id(predecessor):
                    parent = read_run(run_dir(repo_root, predecessor)) or {}
                    if verified_route(parent) == route and parent.get("request_generation"):
                        inherited = parent["request_generation"]
                        break
        if inherited or request_generation:
            data["request_generation"] = inherited or request_generation
    _write_run(dir_, data)
    if chain_parent is not None:
        parent_dir = run_dir(repo_root, chain_parent)
        parent = read_run(parent_dir)
        if parent is not None and parent.get(CONTINUED_BY_FIELD) != run_id:
            _write_run(parent_dir, {**parent, **_seed_successors(parent), CONTINUED_BY_FIELD: run_id})
        _record_successor(repo_root, chain_parent, run_id)
    for earlier in dict.fromkeys(data[k] for k in (RESUMED_FROM_FIELD, SUPERSEDES_FIELD) if isinstance(data.get(k), str)):
        earlier_dir = run_dir(repo_root, earlier)
        held = read_run(earlier_dir)
        named = held.get(SUCCESSORS_FIELD) if held is not None else None
        if held is not None and run_id not in (named if isinstance(named, list) else []):
            _write_run(earlier_dir, {**held, SUCCESSORS_FIELD: [*(named if isinstance(named, list) else _seed_successors(held).get(SUCCESSORS_FIELD, [])), run_id]})
    _write_view(repo_root, dir_, run_id)
    stamp_run_stage(repo_root, run_id, "minted", session_id=session_id or (route["session_id"] if route and data.get("request_generation") else None))
    if route is not None:
        from coordinator_core.tui_status.session_status import SessionStatusStore, registered_session_owner

        try:
            generation = (read_run(dir_) or {}).get("request_generation")
            owner = registered_session_owner(route["session_id"]) if generation else None
            if owner is not None:
                SessionStatusStore().bind_request_run(
                    owner, repo_root, generation, run_id,
                    predecessors=tuple(data[key] for key in (RESUMED_FROM_FIELD, CHAIN_PARENT_FIELD, SUPERSEDES_FIELD)
                                       if isinstance(data.get(key), str)),
                )
        except (OSError, ValueError, TypeError, RuntimeError):
            pass
    return dir_


def _note_entries(dir_: Path, run_id: str) -> list[dict]:
    from coordinator_core.ops.dispatch_emit import run_notes

    return run_notes.entries(Path(dir_) / NOTES_FILE, run_id)


def carried_notes(repo_root: Path, run_id: str) -> list[dict]:
    """`{id, note, at, run, retracted}` entries of this run's `NOTES_FILE` and of the runs it links to
    (`resumed_from`, `chain_parent` and `supersedes`, followed transitively, cycle-safe, at most
    `CARRIED_HOP_CAP` hops), retracted ones included, oldest first, de-duplicated on (note, at)."""
    own_dir = run_dir(repo_root, run_id)
    entries = _note_entries(own_dir, run_id)
    for pid, _rec in _linked_runs(repo_root, run_id, read_run(own_dir) or {}, _NOTE_LINKS):
        entries = _note_entries(run_dir(repo_root, pid), pid) + entries
    return fold_retractions(entries)


def fold_retractions(entries: Iterable[dict]) -> list[dict]:
    """`entries` oldest first, one per (note, at); the entry kept for a key is the first seen, or the
    first retracted copy when any copy is retracted, so a live origin never shadows a retraction."""
    kept: dict[tuple[str, str], dict] = {}
    for e in sorted(entries, key=lambda e: e["at"]):
        key = (e["note"], e["at"])
        held = kept.get(key)
        if held is None or (held["retracted"] is None and e["retracted"] is not None):
            kept[key] = e
    return list(kept.values())


_NOTE_REF = re.compile(r"^(\S+?)[\s:]+(N[1-9][0-9]*)$")


def _split_note_ref(raw: object) -> tuple[object, Optional[tuple[str, str]]]:
    """`(retract_note with a plain `note_id`, (run, id) or None)`: a carried note is named `<run> N<k>` or
    `<run>:N<k>`, as a refire's requirements view shows it."""
    if isinstance(raw, dict) and isinstance(raw.get("note_id"), str):
        m = _NOTE_REF.match(raw["note_id"].strip())
        if m:
            return {**raw, "note_id": m.group(2)}, (m.group(1), m.group(2))
    return raw, None


def _note_to_retract(repo_root: Path, run_id: str, note_id: str, ref: Optional[tuple[str, str]]) -> dict:
    """The note entry `retract_note` names for `run_id`: the run's own `note_id`; else, for a plain id the
    run does not hold or a `<run> N<k>` ref, the one a linked run holds. Raises `LedgerRefused` on a run
    outside the note lineage, an absent note, or one already retracted."""
    own = {e["id"]: e for e in _note_entries(run_dir(repo_root, run_id), run_id)}
    if ref is None:
        held = own.get(note_id)
        if held is None:
            held = next((e for e in reversed(carried_notes(repo_root, run_id)) if e["id"] == note_id), None)
        owner = run_id
    else:
        owner = ref[0]
        if owner != run_id:
            linked = {pid for pid, _rec in _linked_runs(repo_root, run_id, read_run(run_dir(repo_root, run_id)) or {}, _NOTE_LINKS)}
            if owner not in linked:
                raise LedgerRefused(f"run {owner!r} is not in the note lineage of run {run_id!r}")
        held = {e["id"]: e for e in _note_entries(run_dir(repo_root, owner), owner)}.get(note_id)
    if held is None:
        raise LedgerRefused(f"run {owner!r} holds no note {note_id}")
    if held["retracted"] is not None:
        raise LedgerRefused(f"note {note_id} of run {held['run']!r} was already retracted at {held['retracted']['at']}")
    return held


def _note_lineage(repo_root: Path, run_id: str, target: dict) -> set[str]:
    """Safe ids of `run_id`, the target's `run` and `origin_run`, their `_NOTE_LINKS` ancestors and every run a
    recorded forward pointer reaches from any of those, to the end of the chain. Reads only those runs' records."""
    from coordinator_core.ops.dispatch_emit.research_belt_gate_op import _forward_pointers

    lineage = {r for r in (run_id, target.get("run"), target.get("origin_run")) if isinstance(r, str) and safe_id(r)}
    for rid in sorted(lineage):
        lineage |= {pid for pid, _rec in _linked_runs(repo_root, rid, read_run(run_dir(repo_root, rid)) or {}, _NOTE_LINKS)}
    frontier = sorted(lineage)
    while frontier:
        nxt = [r for rid in frontier for r in _forward_pointers(repo_root, rid) if r not in lineage]
        lineage |= set(nxt)
        frontier = sorted(set(nxt))
    return lineage


def _retract_everywhere(repo_root: Path, run_id: str, target: dict, reason: str, sender: str) -> None:
    """Append a retraction of `target` to the `NOTES_FILE` of every run in its lineage (`_note_lineage`) that
    holds a live copy of it (same note and `at`), then re-render the requirements view of each run in it."""
    from coordinator_core.atomic_append import append_line
    from coordinator_core.ops.dispatch_emit import run_notes

    key = (target["note"], target["at"])
    lineage = _note_lineage(repo_root, run_id, target)
    holders: dict[str, str] = {}
    for rid in sorted(lineage):
        for e in _note_entries(run_dir(repo_root, rid), rid):
            if (e["note"], e["at"]) == key and e["retracted"] is None:
                holders[rid] = e["id"]
                break
    for rid, nid in holders.items():
        dest = run_dir(repo_root, rid)
        append_line(dest / NOTES_FILE, run_notes.retraction_line(nid, reason, _now(), sender))
        declare_write(dest / NOTES_FILE)
    for rid in sorted(lineage):
        vdir = run_dir(repo_root, rid)
        if rid != run_id and vdir.is_dir() and _write_view(repo_root, vdir, rid) is not None:
            declare_write(vdir / LEDGER_VIEW_FILE)


_ANCHOR_TURN = re.compile(r"\bturn (\d+)\b")


def _register_claims(root: Path, run_id: str) -> Optional[dict]:
    """What the run's bound sizing holds of the PM's register: `{rel, verbatims [(label, turn, text)],
    rows, sources, unrelated (turns), texts (normalised row and PM-word texts), docs}`; None when
    the run is unbound or its sizing cannot be read."""
    import yaml

    run = read_run(run_dir(root, run_id)) or {}
    rel = run.get("sizing_rel")
    if not (isinstance(rel, str) and rel):
        return None
    try:
        text = _sizing_path(root, rel).read_text(encoding="utf-8")
        sizing = _yaml_safe_load(text)
    except (OSError, LedgerRefused, yaml.YAMLError):
        return None
    sizing = sizing if isinstance(sizing, dict) else {}
    register = rr.read_register(text)
    raw = register.raw if register is not None else {}
    rows = [r for r in (register.rows if register is not None else []) if isinstance(r, dict)]
    sources = [s for s in raw.get(rr.SOURCES_KEY) or [] if isinstance(s, dict) and s.get("doc")]
    unrelated = {e.get("turn") for e in raw.get(rr.UNRELATED_TURNS_KEY) or [] if isinstance(e, dict)}
    verbatims: list[tuple[str, Optional[int], str]] = []
    for item in sizing.get("pm_verbatims") or []:
        words = item.get("text") if isinstance(item, Mapping) else None
        if isinstance(words, str) and words.strip():
            turn = _int_turn(item.get("turn"))
            verbatims.append((f"pm_verbatims turn {turn}" if turn is not None else ORIGIN_PM_VERBATIMS, turn, words.strip()))
    if not verbatims:
        verbatims = [(ORIGIN_PM_VERBATIMS, None, words) for words in pm_words(sizing)]
    return {
        "rel": rel, "verbatims": verbatims, "rows": rows, "sources": sources, "unrelated": unrelated,
        "texts": {_norm(r.get(rr.ROW_TEXT) or "") for r in rows} | {_norm(w) for _, _, w in verbatims},
        "docs": {s["doc"] for s in sources},
    }


def _row_turn(row: Mapping) -> Optional[int]:
    found = _ANCHOR_TURN.search(str(row.get(rr.ROW_ANCHOR) or ""))
    return int(found.group(1)) if found else None


def _owed_from(pred: Mapping, succ: Mapping) -> tuple[list[tuple[str, Optional[int], str]], list[dict], list[dict]]:
    """The `(verbatims, rows, sources)` of `pred` that `succ` lacks, compared by normalised text (rows
    and PM words) or doc. A turn either register lists as unrelated is no one's words to carry."""
    skip = pred["unrelated"] | succ["unrelated"]
    held = set(succ["texts"])
    waived = {_norm(words) for _, turn, words in pred["verbatims"] if turn in skip}
    rows: list[dict] = []
    for row in pred["rows"]:
        key = _norm(row.get(rr.ROW_TEXT) or "")
        if key and key not in held and key not in waived and _row_turn(row) not in skip:
            held.add(key)
            rows.append(row)
    verbatims = []
    for label, turn, words in pred["verbatims"]:
        key = _norm(words)
        if key not in held and turn not in skip:
            held.add(key)
            verbatims.append((label, turn, words))
    sources = [s for s in pred["sources"] if s["doc"] not in succ["docs"]]
    return verbatims, rows, sources


def _carry_register(
    root: Path, from_run: str, to_run: str, *, link: bool = True
) -> tuple[list[str], Optional[list[dict]]]:
    """`carry_register` plus the register rows on disk afterwards (None when no register was written).
    `link=False` sets no `SUPERSEDES_FIELD` or successor pointer; all_of_pm_ask is handed over by value."""
    if not (safe_id(from_run) and safe_id(to_run)) or from_run == to_run:
        return [], None
    dest = run_dir(root, to_run)
    run = read_run(dest)
    if run is None:
        return [], None
    copied: list[str] = []
    on_disk: Optional[list[dict]] = None
    if not any(run.get(k) == from_run for k in _ALL_OF_LINKS):
        if link and not isinstance(run.get(SUPERSEDES_FIELD), str):
            _write_run(dest, {**run, SUPERSEDES_FIELD: from_run})
            _record_successor(root, from_run, to_run)
        else:  # SUPERSEDES_FIELD is one id: a further source hands its flag over by value
            source = read_run(run_dir(root, from_run)) or {}
            src_value, src_at = lineage_all_of(root, from_run, source)
            value, at = _latest_all_of([run, {"all_of_pm_ask": src_value, ALL_OF_AT_FIELD: src_at}])
            if value != bool(run.get("all_of_pm_ask")) or (at and run.get(ALL_OF_AT_FIELD) != at):
                _write_run(dest, {**run, "all_of_pm_ask": value, **({ALL_OF_AT_FIELD: at} if at else {})})
    pred, succ = _register_claims(root, from_run), _register_claims(root, to_run)
    if pred is not None and succ is not None:
        verbatims, owed_rows, owed_sources = _owed_from(pred, succ)

        def edit(rows: list[dict]) -> list[dict]:
            used = {str(r.get(rr.ROW_ID)) for r in rows}
            have = {_norm(r.get(rr.ROW_TEXT) or "") for r in rows}
            made: list[dict] = []
            for row in owed_rows:
                made.append({**row, rr.ROW_CLAIMED_BY: []})
            for label, turn, words in verbatims:
                made.append({
                    rr.ROW_TEXT: words, rr.ROW_ANCHOR: label, rr.ROW_SURFACE: ROW_SURFACE,
                    rr.ROW_STATUS: rr.STATUS_OPEN, rr.ROW_CLAIMED_BY: [],
                })
            out = list(rows)
            copied.clear()
            for row in made:
                if _norm(row[rr.ROW_TEXT]) in have:
                    continue
                have.add(_norm(row[rr.ROW_TEXT]))
                new_id = _next_id(out, used)
                used.add(new_id)
                out.append({**row, rr.ROW_ID: new_id})
                copied.append(new_id)
            return out

        if owed_rows or verbatims or owed_sources:
            on_disk = _mutate_register(root, succ["rel"], edit, extra_sources=owed_sources)
            copied.extend(f"source:{s['doc']}" for s in owed_sources)
    moved = carry_notes(root, [from_run], to_run, link=link)
    copied.extend(str(e["id"]) for e in moved)
    _write_view(root, dest, to_run, on_disk)
    return copied, on_disk


def carry_register(repo_root: Path, from_run: str, to_run: str) -> list[str]:
    """Copy the PM's register of `from_run` onto `to_run`'s bound sizing: every `pm_verbatims` turn, register
    row and `sources` doc it lacks (by normalised text, or doc), and the live notes `to_run` does not
    already read through its lineage; links `to_run` to `from_run` (`SUPERSEDES_FIELD`) when no link names it,
    so all_of_pm_ask resolves across. A run without a bound sizing copies notes only. Returns what was
    copied: new row ids, `source:<doc>`, note ids. Idempotent."""
    return _carry_register(Path(repo_root), from_run, to_run)[0]


def register_shrinks(repo_root: Path, from_run: str, to_run: str) -> list[str]:
    """What `from_run`'s register holds that `to_run`'s lacks, as `pm_verbatims turn <n>`, row ids of
    `from_run` and `source <doc>`; [] when either run has no readable bound sizing (nothing to compare).
    Run it after `carry_register`: a mint is shrinking only when this is non-empty then."""
    root = Path(repo_root)
    if not (safe_id(from_run) and safe_id(to_run)) or from_run == to_run:
        return []
    pred, succ = _register_claims(root, from_run), _register_claims(root, to_run)
    if pred is None or succ is None:
        return []
    verbatims, rows, sources = _owed_from(pred, succ)
    held = {_norm(w) for _, _, w in verbatims}
    return [
        *(label for label, _, _ in verbatims),
        *(str(r.get(rr.ROW_ID)) for r in rows if _norm(r.get(rr.ROW_TEXT) or "") not in held),
        *(f"source {s['doc']}" for s in sources),
    ]


def _seedable_words(sizing: Mapping, foreign: Mapping[int, str]) -> list[tuple[str, str]]:
    """`(text, anchor)` for `pm_words` minus the turns bind must not seed: a turn the sizing's register lists in
    `unrelated_turns`, one proven foreign this bind, and one an existing register row covers
    (the `requirement_register.coverage_gaps` rule)."""
    register = (sizing.get(rr.REGISTER_KEY) if isinstance(sizing.get(rr.REGISTER_KEY), Mapping) else {}) or {}
    skip = {n for e in register.get(rr.UNRELATED_TURNS_KEY) or [] if isinstance(e, Mapping) and (n := _int_turn(e.get("turn"))) is not None}
    skip.update(foreign)
    needles = [n for r in register.get(rr.ROWS_KEY) or [] if isinstance(r, Mapping) and (n := _norm(r.get(rr.ROW_TEXT) or ""))]
    verbatims = [v for v in sizing.get("pm_verbatims") or [] if isinstance(v, Mapping)]
    if not any(isinstance(v.get("text"), str) and v["text"].strip() for v in verbatims):
        return [(t, ORIGIN_PM_VERBATIMS) for t in pm_words(sizing) if not any(n in _norm(t) for n in needles)]
    out = []
    for v in verbatims:
        text = v.get("text")
        if not (isinstance(text, str) and text.strip()) or _int_turn(v.get("turn")) in skip:
            continue
        if not any(n in _norm(text) for n in needles):
            turn = _int_turn(v.get("turn"))
            out.append((text.strip(), ORIGIN_PM_VERBATIMS if turn is None else f"{ORIGIN_PM_VERBATIMS} turn {turn}"))
    return out


def validate_owned_red(raw: object) -> list[dict]:
    """`[{nodeid, owner_run_id, reason?}]` as clean entries; a malformed entry raises ValueError naming its index."""
    if not isinstance(raw, (list, tuple)):
        raise ValueError("owned_red must be a list of {nodeid, owner_run_id}")
    out: list[dict] = []
    for i, entry in enumerate(raw):
        if not isinstance(entry, Mapping):
            raise ValueError(f"owned_red[{i}] is not an object with nodeid and owner_run_id")
        nodeid, owner = entry.get("nodeid"), entry.get("owner_run_id")
        if not isinstance(nodeid, str) or "::" not in nodeid.strip():
            raise ValueError(f"owned_red[{i}].nodeid {nodeid!r} is not a pytest node id (path::test)")
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError(f"owned_red[{i}].owner_run_id is empty")
        reason = entry.get("reason")
        out.append({"nodeid": nodeid.strip(), "owner_run_id": owner.strip(), "reason": reason.strip() if isinstance(reason, str) else ""})
    return out


def validate_pre_existing(raw: object) -> list[dict]:
    """`[{nodeid, reason}]` as clean entries; a malformed entry raises ValueError naming its index."""
    if not isinstance(raw, (list, tuple)):
        raise ValueError("pre_existing must be a list of {nodeid, reason}")
    out: list[dict] = []
    for i, entry in enumerate(raw):
        if not isinstance(entry, Mapping):
            raise ValueError(f"pre_existing[{i}] is not an object with nodeid and reason")
        nodeid, reason = entry.get("nodeid"), entry.get("reason")
        if not isinstance(nodeid, str) or "::" not in nodeid.strip():
            raise ValueError(f"pre_existing[{i}].nodeid {nodeid!r} is not a pytest node id (path::test)")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(f"pre_existing[{i}].reason is empty")
        out.append({"nodeid": nodeid.strip(), "reason": reason.strip()})
    return out


def _lettered_entries(text: object) -> list[tuple[str, str]]:
    """One `relayed` entry `(label) part` per lettered part of `text`; `_append_rows` skips one the
    register already holds."""
    from coordinator_core.ops.dispatch_emit import stated_parts

    body = str(text or "")
    slug = _method_slug(body)
    return [
        (f"({p.label}) {p.text}", method_step.mark_anchor(ORIGIN_RELAYED, slug, p.label) if slug else ORIGIN_RELAYED)
        for p in stated_parts.lettered_parts(body)
    ]


_PM_METHOD_RE = re.compile(
    r"perf(?:ormance)? budget from (?:the )?code|\bno new files\b|\bMIT[- ](?:licen[sc]ed )?code\b|clean[- ]room"
    r"|prune (?:the )?branches|stop asking (?:the )?PM|strictly as code guards"
    r"|\b(?:do not|don't|never) add\b[^.\n]{0,80}AGENTS\.md",
    re.IGNORECASE,
)


def _pm_method_clauses(text: object, origin: str) -> list[tuple[str, str]]:
    """One `(sentence, <origin>#method-step:<slug>/m<n>)` entry per sentence of a PM turn that names a
    method constraint (perf budget from code, no new files, MIT or clean-room code, prune branches,
    stop asking the PM, code guards only, nothing added to AGENTS.md). The sentence is the PM's own
    words, whatever invective surrounds it; `_append_rows` skips a clause the register already holds."""
    out: list[tuple[str, str]] = []
    for sentence in _LAST_SENTENCE_RE.split(str(text or "")):
        m = _PM_METHOD_RE.search(sentence)
        if m is None or not sentence.strip():
            continue
        slug = "-".join(re.findall(r"[a-z0-9]+", m.group(0).lower())[:_LEAD_WORDS])
        out.append((sentence.strip(), method_step.mark_anchor(origin, slug, f"m{len(out) + 1}")))
    return out


_METHOD_LEAD_RE = re.compile(r"\b(?:method|steps?)\b", re.IGNORECASE)
_LEAD_WORDS = 6
_LAST_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+|\n")


def _method_slug(text: str) -> str:
    """The slug of the sentence introducing the first `(a)` when it names a method or steps, else ''
    (a plain lettered list is not a method and mints unmarked rows; "method" or "step" earlier in
    a longer relayed text, e.g. a quoted error, does not make its lettered clauses method steps)."""
    m = re.search(r"(?<![\w(])\(a\)", text, re.IGNORECASE)
    lead = _LAST_SENTENCE_RE.split(text[: m.start()].rstrip() if m else "")[-1]
    if not _METHOD_LEAD_RE.search(lead):
        return ""
    words = re.findall(r"[a-z0-9]+", lead.lower())
    return "-".join(words[-_LEAD_WORDS:])


def _slice_entries(sizing: Mapping) -> list[tuple[str, str]]:
    """A sibling slice shares its `pm_verbatims` with every other slice, so it seeds none of them:
    its register already holds the rows the split assigned it, else its `intent` is its one row,
    anchored `relayed` when the slice's `em_analysis.ask_source` is relayed and `ask` otherwise.
    Context stamped on the slice (`em_brief`, `em_context_paths`) is the relayer's words: it adds a
    second row anchored `relayed` whatever the slice's own source."""
    register = sizing.get(rr.REGISTER_KEY)
    if isinstance(register, Mapping) and register.get(rr.ROWS_KEY):
        return []
    intent = sizing.get("intent")
    origin = ORIGIN_RELAYED if slice_ask_source(sizing) == ASK_SOURCE_RELAYED else ORIGIN_ASK
    entries = [(intent, origin)] if isinstance(intent, str) and intent.strip() else []
    brief = read_em_brief(sizing)
    paths = read_em_context_paths(sizing)
    if brief or paths:
        lines = ([brief] if brief else []) + [f"Context files: {p}" for p in paths]
        entries.append(("\n".join(lines), ORIGIN_RELAYED))
    return entries


def _earlier_with(run: Mapping, rel: str, *, drop: str = "") -> list[str]:
    """The run's `EARLIER_SIZINGS_FIELD` plus `rel` (deduped, arrival order), without `drop`."""
    kept = [s for s in run.get(EARLIER_SIZINGS_FIELD) or [] if isinstance(s, str) and s != drop]
    return kept if rel in kept else [*kept, rel]


def _inherited_revisions(
    root: Path, run: Mapping, rebound_from: Optional[str], target_rel: str,
) -> list[tuple[str, str]]:
    """`(text, anchor)` of each revision row still open or partial on a sizing other than `target_rel`
    that this run inherits: `rebound_from` (the sizing it was bound to before), and the sizing each
    run of its `resumed_from` chain was bound to. An unresolved original PM obligation also carries over, including a deferred row;
    a sizing that cannot be read carries nothing."""
    target = run_token.normalize_sizing_rel(root, target_rel)
    sources: list[str] = []

    def add(rel: object) -> None:
        if isinstance(rel, str) and rel and rel not in sources and run_token.normalize_sizing_rel(root, rel) != target:
            sources.append(rel)

    add(rebound_from)
    visited: set[str] = set()
    cur: Mapping = run
    for _ in range(CARRIED_HOP_CAP):
        prev = cur.get(RESUMED_FROM_FIELD)
        if not (isinstance(prev, str) and safe_id(prev)) or prev in visited:
            break
        visited.add(prev)
        cur = read_run(run_dir(root, prev)) or {}
        add(cur.get("sizing_rel"))
    out: dict[tuple[str, bool], str] = {}
    for rel in sources:
        try:
            register = rr.read_register(_sizing_path(root, rel).read_text(encoding="utf-8"))
        except (OSError, LedgerRefused):
            continue
        for row in register.rows if register is not None else ():
            text = str(row.get(rr.ROW_TEXT) or "").strip()
            anchor = row.get(rr.ROW_ANCHOR)
            if not text or not isinstance(anchor, str):
                continue
            status = row.get(rr.ROW_STATUS)
            original = rr.pm_obligation(anchor)
            if original:
                if status == rr.STATUS_MET and row.get(rr.ROW_WIRED) is True:
                    continue
            elif _origin(anchor)[0] not in (ORIGIN_REVISION, ORIGIN_REQUIREMENT) or status not in (rr.STATUS_OPEN, rr.STATUS_PARTIAL):
                continue
            out.setdefault((text, original), anchor)
    return [(text, anchor) for (text, _), anchor in out.items()]


def _queued_anchor(entry: Mapping) -> str:
    """The register anchor `bind` gives one queued inbox entry."""
    if entry.get("origin") == PM_ORIGIN_PARAM:
        return ORIGIN_PM_VERBATIMS
    at = str(entry.get("at") or _now())
    if entry.get("kind") == ORIGIN_REQUIREMENT:
        return _requirement_anchor(at, entry.get("from"))
    return _revision_anchor(at, entry.get("from"))


def bind(
    repo_root: Path, run_id: str, sizing_rel: str, *, ask_text: Optional[str] = None,
    relayed_text: Optional[str] = None, plan_rows: Sequence[tuple[str, str]] = (),
) -> Optional[Ledger]:
    """Bind a ledger-bearing run to its sizing and seed that sizing's register: the PM's words,
    the raw ask, then every queued revision. `plan_rows` (`(row id, title)`, spine order) seed one
    `plan-row:<id>` row each, only when the register would otherwise hold no judged or withheld
    row. Idempotent; a run without run.json is left alone (None). A run already bound to another
    sizing rebinds to `sizing_rel` when it is the newer (`run_token.sizing_stamp`, against the stamp
    taken when the bound sizing was bound) and lists the prior one under `EARLIER_SIZINGS_FIELD`
    for the sizing agent's validity check; an older `sizing_rel` is only listed there, the binding
    and its register untouched; equal stamps rebind to `sizing_rel`. A first bind to `sizing_rel`
    (a rebind, or a run resuming a predecessor bound to another sizing) carries each open or partial
    revision row of those sizings onto its register, once (`_inherited_revisions`). Raises LedgerRefused when a sizing is unreadable or the write is refused."""
    root = Path(repo_root)
    dir_ = run_dir(root, run_id)
    run = read_run(dir_)
    if run is None:
        return None
    bound = run.get("sizing_rel")
    import yaml

    try:
        incoming_path = _sizing_path(root, sizing_rel)
        stamp = run_token.sizing_stamp(root, sizing_rel)
        parsed_key = _file_key(incoming_path)
        sizing = _parsed_sizing(root, sizing_rel, incoming_path)
    except (OSError, yaml.YAMLError) as exc:
        raise LedgerRefused(f"cannot read sizing {sizing_rel}: {exc}") from exc
    rebinding = False
    if bound and run_token.normalize_sizing_rel(root, bound) != run_token.normalize_sizing_rel(root, sizing_rel):
        held = run.get(SIZING_STAMP_FIELD)
        if stamp < (held if isinstance(held, int) else run_token.sizing_stamp(root, bound)):
            earlier = _earlier_with(run, sizing_rel)
            _write_run(dir_, {**run, EARLIER_SIZINGS_FIELD: earlier})
            return _write_view(root, dir_, run_id)
        rebinding = True
    sizing = sizing if isinstance(sizing, dict) else {}
    foreign = foreign_turns(root, sizing, ask_text, relayed_text)
    if rr.is_sibling_slice(sizing):
        entries = _slice_entries(sizing)
    elif relayed_text and relayed_text.strip():
        entries = []
    else:
        entries = _seedable_words(sizing, foreign)
    entries.extend(_lettered_entries(read_em_brief(sizing)))
    register = (sizing.get(rr.REGISTER_KEY) if isinstance(sizing.get(rr.REGISTER_KEY), Mapping) else {}) or {}
    rows_now = [r for r in register.get(rr.ROWS_KEY) or [] if isinstance(r, Mapping)]
    asked = any(method_step.split_anchor(r.get(rr.ROW_ANCHOR))[0] in (ORIGIN_ASK, ORIGIN_RELAYED) for r in rows_now)
    held = {str(r.get(rr.ROW_TEXT) or "").strip() for r in rows_now}
    # A reused sizing already holds its first ask: a later, different ask is a revision of it.
    for text, origin in ((ask_text, ORIGIN_ASK), (relayed_text, ORIGIN_RELAYED)):
        if text and text.strip():
            fresh = asked and text.strip() not in held
            entries.append((text, f"{ORIGIN_REVISION}@{_now()}" if fresh else origin))
            entries.extend(_pm_method_clauses(text, origin))
    queued = _inbox(dir_)
    entries.extend(
        (e["text"], _queued_anchor(e))
        for e in queued
    )
    for e in queued:
        if e.get("origin") == PM_ORIGIN_PARAM:
            entries.extend(_pm_method_clauses(e["text"], ORIGIN_PM_VERBATIMS))
    on_disk: Optional[list[dict]] = None
    if entries or foreign or plan_rows:
        parsed_rows = _parsed_register_rows(register)
        on_disk = _append_rows(
            root, sizing_rel, entries, drop_turns=foreign, plan_rows=plan_rows,
            snapshot=(parsed_rows, parsed_key) if parsed_rows is not None else None,
        )
    if not bound or rebinding:
        inherited = _inherited_revisions(root, run, bound if rebinding else None, sizing_rel)
        if inherited:
            on_disk = _append_rows(root, sizing_rel, inherited, reuse={})
        updated = {**run, "sizing_rel": sizing_rel, SIZING_STAMP_FIELD: stamp}
        baseline = _register_baseline(on_disk if on_disk is not None else _parsed_register_rows(register))
        if baseline:
            updated[REGISTER_BASELINE_FIELD] = baseline
        else:
            updated.pop(REGISTER_BASELINE_FIELD, None)
        if rebinding:
            updated[EARLIER_SIZINGS_FIELD] = _earlier_with(run, bound, drop=sizing_rel)
        _write_run(dir_, updated, was=bound if rebinding else None)
        superseded = run.get(SUPERSEDES_FIELD)
        if isinstance(superseded, str) and safe_id(superseded):
            on_disk = _carry_register(root, superseded, run_id)[1] or on_disk
    if queued:
        (dir_ / INBOX_FILE).unlink(missing_ok=True)
    return _write_view(root, dir_, run_id, on_disk if on_disk is not None else _parsed_register_rows(register))


def _row_digest(row: Mapping) -> str:
    return hashlib.sha256(str(row.get(rr.ROW_TEXT) or "").strip().encode("utf-8")).hexdigest()[:16]


def _register_baseline(rows: Optional[Sequence]) -> dict:
    """`{row id: text digest}` of the live (not superseded) rows of `rows`; {} when there are none."""
    return {
        r[rr.ROW_ID]: _row_digest(r) for r in rows or ()
        if isinstance(r, Mapping) and isinstance(r.get(rr.ROW_ID), str) and r.get(rr.ROW_STATUS) != "superseded"
    }


def register_drift(repo_root: Path, run_id: str, sizing_rel: Optional[str] = None) -> list[str]:
    """Ids of the rows the run was built from that its bound sizing's register no longer carries as they
    were: absent, reworded or superseded. Rows added since (the run's own seeding, a revise row) are not
    drift. [] for a run with no baseline (bound before it was recorded), one bound to another sizing than
    `sizing_rel`, or an unreadable sizing: the caller then treats the run as unchanged."""
    root = Path(repo_root)
    run = read_run(run_dir(root, run_id))
    baseline = run.get(REGISTER_BASELINE_FIELD) if run else None
    bound = run.get("sizing_rel") if run else None
    if not isinstance(baseline, dict) or not baseline or not isinstance(bound, str):
        return []
    if sizing_rel and run_token.normalize_sizing_rel(root, bound) != run_token.normalize_sizing_rel(root, sizing_rel):
        return []
    import yaml

    try:
        sizing = _parsed_sizing(root, bound, _sizing_path(root, bound))
    except (LedgerRefused, OSError, yaml.YAMLError):
        return []
    if not isinstance(sizing, dict):
        return []
    register = sizing.get(rr.REGISTER_KEY)
    rows = register.get(rr.ROWS_KEY) if isinstance(register, Mapping) else None
    now = {
        r[rr.ROW_ID]: r for r in rows or ()
        if isinstance(r, Mapping) and isinstance(r.get(rr.ROW_ID), str)
    }
    return sorted(
        rid for rid, digest in baseline.items()
        if rid not in now or now[rid].get(rr.ROW_STATUS) == "superseded" or _row_digest(now[rid]) != digest
    )


def _parsed_sizing(root: Path, sizing_rel: str, path: Path) -> object:
    """`path` parsed; a sizing the open `sizing_memo` scope already parsed is not parsed again."""
    from coordinator_core.ops.dispatch_emit.sizing_fire import SizingFireRefused, load_sizing

    try:
        return load_sizing(root, sizing_rel)
    except SizingFireRefused:
        return _yaml_safe_load(path.read_text(encoding="utf-8"))


def _parsed_register_rows(register: Mapping) -> Optional[list]:
    """The register rows of an already-parsed sizing when every row is a mapping with a string id and
    text (what `rr.read_register` would return for them), else None: the caller re-reads the file."""
    rows = register.get(rr.ROWS_KEY)
    if not isinstance(rows, list) or not rows:
        return None
    for r in rows:
        if not (isinstance(r, dict) and isinstance(r.get(rr.ROW_ID), str) and r[rr.ROW_ID]
                and isinstance(r.get(rr.ROW_TEXT), str)):
            return None
    return rows


def _note_canvas_conflicts(root: Path, dir_: Path, sizing_rel: Optional[str], note: str) -> list[dict]:
    """Contradictions between `note` and the PM's words plus the SETTLED.md decisions of the canvases
    governing the run's footprint; [] when none or a source is unreadable. Pure reads, never raises."""
    import yaml

    from coordinator_core.canvas_contradiction import contradictions, governing_sources

    sizing = None
    if sizing_rel:
        try:
            loaded = _yaml_safe_load(_sizing_path(Path(root), sizing_rel).read_text(encoding="utf-8"))
            sizing = loaded if isinstance(loaded, dict) else None
        except (LedgerRefused, OSError, yaml.YAMLError):
            sizing = None
    footprint = run_footprint(root, dir_, sizing_rel)
    paths = sorted(footprint[0]) + footprint[1] if footprint is not None else []
    return contradictions(note, governing_sources(root, sizing, paths))


def _conflict_warning(conflicts: list[dict]) -> str:
    return " ".join(f"note contradicts {c['source_ref']}: {c['reason']}." for c in conflicts)


def _conflict_fields(conflicts: Optional[list[dict]]) -> dict:
    return {"canvas_conflicts": conflicts, "warning": _conflict_warning(conflicts)} if conflicts else {}


def _noted_line(note: str, conflicts: list[dict]) -> bytes:
    obj = {"note": note.strip(), "at": _now()}
    if conflicts:
        obj["canvas_conflicts"] = conflicts
    return (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")


def _same_session(ask_stage: Mapping, warp_stage: Optional[Mapping]) -> bool:
    """True only when the ask's and the warp run's stage records both name the same session: the ask's
    `warp_run` link is a sizing-keyed guess, and a note follows it only once the sessions are proven equal."""
    a = ask_stage.get("session_id")
    w = (warp_stage or {}).get("session_id")
    return isinstance(a, str) and bool(a) and a == w


def _park_reevaluation(root: Path, run_id: str) -> dict:
    """`{park_reevaluation: [...]}`: `run_id`'s parked stage_wait waiters re-evaluated after a withhold shrank its
    write set; a failure yields `park_reevaluation_error` and an empty list, never a refusal."""
    try:
        from coordinator_core.ops.dispatch_emit import stage_wait

        return {"park_reevaluation": stage_wait.release_on_holder_release(Path(root), run_id)}
    except Exception as exc:  # noqa: BLE001 -- the withhold stands; the waiters stay parked
        return {"park_reevaluation": [], "park_reevaluation_error": f"{type(exc).__name__}: {exc}"}


def _parked_successor_of(root: Path, run_id: str, run: Mapping) -> Optional[str]:
    """The id of the parked pre-stage successor of staged run `run_id`, else None: among the runs `run` records as
    its successors (`SUCCESSORS_FIELD`, `CONTINUED_BY_FIELD`), the first in sorted order named `warp-<sizing
    stem>-*` with `resumed_from == run_id`, a live `stop_after=plan` marker and no manifest. No folder is listed."""
    from coordinator_core.ops.dispatch_emit import ask_contract as ac, op

    sizing_rel = run.get("sizing_rel")
    if not isinstance(sizing_rel, str) or not sizing_rel:
        return None
    head = f"warp-{op._unstamped_stem(sizing_rel)}-"
    named = run.get(SUCCESSORS_FIELD)
    recorded = {n for n in [run.get(CONTINUED_BY_FIELD), *(named if isinstance(named, list) else [])]
                if isinstance(n, str) and n.startswith(head) and safe_id(n)}
    for name in sorted(recorded):
        cand = run_dir(root, name)
        found = read_run(cand) if cand.is_dir() else None
        if (
            found is not None and found.get(RESUMED_FROM_FIELD) == run_id
            and not (cand / "manifest.json").exists() and ac.stop_after_plan_live(cand)
        ):
            return name
    return None


def _xs_stop_after_refusal(root: Path, dir_: Path, run: Mapping, stop_after: str) -> Optional[str]:
    """The refusal of `stop_after` on a run that has staged or is halted and is bound to a sizing recorded XS, else None.

    A live run that has not staged takes it: the caller is saying "don't build yet", and the stage halt answers.
    An unreadable sizing or marker is None."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.sizing_fire import load_sizing, xs_stop_after_refusal

    sizing_rel = run.get("sizing_rel")
    if not (isinstance(sizing_rel, str) and sizing_rel.strip()):
        return None
    try:
        marker = halted_run.read_strict(dir_)
        staged_or_halted = (dir_ / "manifest.json").exists() or (
            marker is not None and marker.get("status") == halted_run.STATUS_HALTED
        )
        if not staged_or_halted:
            return None
        return xs_stop_after_refusal(load_sizing(root, sizing_rel), stop_after)
    except Exception:  # noqa: BLE001 -- an unreadable sizing or marker leaves the revise to its other gates
        return None


def _mint_parked_successor(
    root: Path, run_id: str, run: Mapping, dir_: Path, sender: Optional[str],
) -> str:
    """The pre-stage successor of staged run `run_id` that parks after plan, minted once per staged run: an
    existing one (`_parked_successor_of`) is returned, else a fresh run is started in the same lineage, bound
    to the staged run's sizing and ask text, and given the `stop_after=plan` marker. The staged run gains the
    `successor_runs` pointer `start` records and nothing else. Refuses a run with no bound sizing."""
    from coordinator_core.ops.dispatch_emit import ask_contract as ac, op

    sizing_rel = run.get("sizing_rel")
    if not isinstance(sizing_rel, str) or not sizing_rel:
        raise LedgerRefused(
            f"the run has staged and is bound to no sizing: stop_after={STOP_AFTER_PLAN} has no sizing to mint a successor for"
        )
    existing = _parked_successor_of(root, run_id, run)
    if existing is not None:
        return existing
    succ = op.mint_warp_run_id(sizing_rel)
    succ_dir = start(root, succ, resumed_from=run_id, all_of_pm_ask=bool(run.get("all_of_pm_ask")),
                     verified_em_route=route_from_lineage(root, run_id))
    carried = {"sizing_rel": sizing_rel}
    for key in (SIZING_STAMP_FIELD, EARLIER_SIZINGS_FIELD, REGISTER_BASELINE_FIELD, EM_FAMILY_FIELD):
        if key in run:
            carried[key] = run[key]
    _write_run(succ_dir, {**(read_run(succ_dir) or {}), **carried})
    declare_write(succ_dir / RUN_FILE)
    if _write_view(root, succ_dir, succ) is not None:
        declare_write(succ_dir / LEDGER_VIEW_FILE)
    declare_write(succ_dir / ac.RUN_STAGE_FILE)
    from coordinator_core.atomic_replace import atomic_write_bytes

    for name in (ac.RELAYED_ASK_FILE, ac.ASK_TEXT_FILE):
        try:
            body = (dir_ / name).read_bytes()
        except OSError:
            continue
        atomic_write_bytes(succ_dir / name, body, preserve_mode=False)
        declare_write(succ_dir / name)
    ac.write_stop_after_marker(succ_dir, STOP_AFTER_PLAN, sender)
    declare_write(succ_dir / STOP_AFTER_FILE)
    return succ


def revise(
    repo_root: Path, run_id: str, *, verbatim: Optional[str] = None, all_of_pm_ask: Optional[bool] = None,
    out_of_scope: Sequence[str] = (), note: Optional[str] = None, sender: Optional[str] = None,
    withhold_paths: Sequence = (), release_withhold: Sequence = (), credit_chunks: Sequence = (), build_only: bool = False,
    outcome: Optional[dict] = None, stop_after: Optional[str] = None, retract_note: Optional[dict] = None,
    claim: bool = False, owned_red: Sequence = (), pre_existing: Sequence = (), add_paths: Sequence = (), retract_row: Optional[dict] = None,
    widened: Sequence = (), accept_partial: Sequence = (), ledger_verdict: Optional[dict] = None,
    base_ref: Optional[str] = None, order_rows: Optional[Sequence] = None,
    origin: Optional[str] = None, turn: Optional[Mapping] = None, unwiden: Sequence = (),
    exit_criterion: Optional[str] = None, add_writes: Sequence = (), park_rows: Sequence = (),
    widen_row: Sequence = (), move_widened: Optional[Mapping] = None, test_targets: Sequence = (),
    requirement: Optional[str] = None, revision_kind: Optional[str] = None, post_landing: Sequence[str] = (),
) -> tuple[Ledger, Path, Optional[str]]:
    """Append the EM's revision (and/or set the flag) on an emitted run: a register row when the
    run's sizing is bound, else a queued revision `bind` folds in. `origin="pm"` with a cited `turn`
    (`{session, ts}`) re-carries the PM's own words: the row (or queued revision) is PM-origin
    (`pm_verbatims`), never a `revision` row; `origin` pm without a `verbatim` and a turn refuses. `note` is free text that is
    not a requirement: it is persisted to `NOTES_FILE` and adds no row or queued revision. Any non-empty `verbatim`
    is a requirement and always adds a row: free text belongs in `note`. `out_of_scope` ids are deferred
    in the same register write as the revision row, the verbatim being their ruling; it needs that
    verbatim and a bound sizing; that verbatim is only the ruling's quote and adds no row, and a
    repeated call changes nothing. `sender` names the peer session that sent the revision; it is
    stamped on the row anchor (`revision@<UTC> from <sender>`) and, for a queued revision, on the
    inbox entry. A run with no run.json yet (held, not emitted) queues a `verbatim` in its inbox,
    which `bind` folds in, only when an engine-minted parent record lists the run id (any other
    unknown id refuses and creates no directory); the flag, `out_of_scope` and `withhold_paths` need an emitted run and refuse.
    `withhold_paths` (`[{path, reason}]`, `run_withhold.validate` before any write) rules product paths
    out of the run's terminal commit: it is recorded to the run's `withhold.jsonl`, needs no bound
    sizing, adds no register row and no inbox entry, and alone satisfies the non-empty precondition.
    `post_landing` (register row ids) stamps `proof_class: post_landing` on each bound row, which then
    lands owed instead of met; an unknown or closed row, or an id also in `out_of_scope`, refuses with
    nothing written.
    `add_paths` (repo-relative paths) names write paths the run was not sized for: any outside the run's
    write set widens it through an engine-written row on the sizing's plan spine
    (`outcome["footprint_widened"] = [{row, paths}]`); with no readable plan it refuses, naming the
    routes (a new ask, or resize the sizing), and nothing is written. `withhold_paths` outside the
    footprint widen the same way. A `note` never widens: it is stored as written, whatever paths it names
    ("do not edit X" included); only `add_paths` or a PM verbatim does. With an `outcome`, a note whose
    edit clauses name paths outside the footprint also sets `outcome["note_uncovered"] = {paths, reason}`,
    the reason naming the `add_paths` resend; a warning only, never a refusal or a row. A `verbatim` is read by the same
    extraction: uncovered paths widen through `_widen_footprint`; with no plan to take the row the verbatim
    is not stored and `outcome["verbatim_refused"] = {paths, reason}` carries the follow-up route (no
    `outcome`: LedgerRefused).
    `accept_partial` (`[{chunk, reason}]`, `run_accept_partial.validate` before any write) rules PARTIAL
    chunks good enough to release their dependents on the refire: recorded to the run's
    `accept_partial.jsonl`, same preconditions and effects as `withhold_paths`; a BLOCKED chunk stays held.
    `park_rows` (`[{row, reason}]`, `run_park_rows.validate` before any write; the reason is required) parks
    rows out of dispatch: recorded to the run's `parked_rows.jsonl`, same preconditions and effects as
    `withhold_paths`; the next emit, a refire included, holds each parked row and its dependents out of the waves.
    `credit_chunks` (`[{chunk, evidence}]`, `run_credit.validate` before any write) marks stranded
    chunks complete: recorded to the run's `credit.jsonl`, same preconditions and effects as
    `withhold_paths`; the re-fired terminal commit re-grades the named chunks.
    `order_rows` (chunk ids, `run_order.validate` before any write; each must be a row of the bound
    plan's spine, else it refuses) rules which rows a refire schedules first: recorded to the run's
    `order.jsonl`, same preconditions and effects as `credit_chunks`; `[]` clears the order.
    `build_only=True` rules the research half done or abandoned: it removes the bound sizing's `research`
    block (`_research_sizing.drop_research_block`) so the ask gate stops reading it as a research sizing.
    It needs an emitted run bound to a sizing (else it refuses and writes nothing), adds no row, and
    alone satisfies the non-empty precondition; `outcome`, when given, receives `research_dropped`.
    `stop_after` (only `STOP_AFTER_PLAN`; any other value refuses) parks the run after planning: it
    needs an emitted run whose record dir holds no `manifest.json` (a staged run cannot be parked),
    writes `STOP_AFTER_FILE` atomically, adds no row, and alone satisfies the non-empty precondition;
    a repeat rewrites the marker.
    `base_ref` (a non-blank string without whitespace; anything else refuses) rules the git ref every
    premise check of the run's plan evaluates against: it needs an emitted run, writes `BASE_REF_FILE`
    atomically (a later revise overwrites it), adds no row, and alone satisfies the non-empty
    precondition; `ask_contract.run_base_ref` finds it again through the run's sizing on a refire.
    `retract_note` (`{note_id, reason}`, `run_notes.validate_retract` before any write) withdraws one of
    this run's notes as applied or superseded: it needs an emitted run (a halted one qualifies), refuses
    an id the run's `NOTES_FILE` lacks or already retracted, appends a retraction line to `NOTES_FILE`
    (nothing is deleted), adds no row, and alone satisfies the non-empty precondition.
    A `verbatim` equal (after strip) to a live revision row on the register, or to a queued inbox
    entry, mints nothing and returns that row's id. `retract_row` (`{row_id, reason}`) deletes one
    open, unclaimed revision row of the bound sizing's register (not claimed by a plan either),
    adds no row, refuses otherwise with nothing written, and alone satisfies the non-empty
    precondition; the same verbatim sent afterwards mints a fresh row. `retract_row.engine_garbage=true`
    (the EM's drop of an engine-written row, reason required, no PM verbatim) deletes the row whatever
    its status or claim, but never a `GARBAGE_PROTECTED_ORIGINS` row (PM, ask or relayed words).
    A `verbatim` that is a JSON-RPC error envelope (`error_envelope_code`) refuses before any write.
    `claim=True` records a ruling as work: it needs a non-empty `verbatim` (the row it mints), an
    emitted run bound to a sizing, and a sizing whose `plan:` edge names a plan whose
    `register_claims.sizing` is that sizing, else it refuses with nothing written. After the row is
    minted it appends the id to the plan's `register_claims.rows` with its pin (an id already
    claimed is left as is) and adds the id to `ruled` on the plan's ledger-halt pointer when one
    exists. `outcome["claimed"]` receives `[id]`. It cannot combine with `out_of_scope`, which adds no row.
    A `verbatim` naming live plan-spine rows by id (`C2 must also ...`) binds its minted row to them: the id
    joins those rows' `register_rows` and the plan's `register_claims.rows` (`_bind_to_named_rows`), and
    `outcome["claimed"]` receives `[id]`; a plan that cannot take the claim leaves the row unclaimed.
    `unwiden` (`[{row, reason}]`, both non-empty strings) withdraws engine-written footprint rows: each
    `row` must be a `W<n>` row of the bound plan's spine whose body starts with `ENGINE_WIDEN_MARKER` and
    whose disposition is `open`, and no surviving row may depend on it; any other row refuses with
    nothing written. It removes the row from the spine and tombstones it in the widen record of this run
    and of each predecessor that holds the row (`in_run_widen.record_unwiden`), so `run_footprint` stops
    covering its paths and `_widen_footprint` never reuses the id. It alone satisfies the non-empty
    precondition, combines with `note` only, needs an emitted run bound to a sizing with a readable plan,
    and is never rerouted to an executing run; `outcome["unwidened"] = [{row, paths, still_covered}]`.
    `move_widened` (`{path, from, to, reason}`, all non-empty strings, `from` != `to`) moves one widened path
    from one open row of the bound plan's spine to another, in one witnessed call: the plan row's `writes`
    and the run's widen record both name the new row afterwards (`in_run_widen.record_move`). It refuses,
    writing nothing, when the source never held the path, either row is closed, the path is the source
    row's own planned write, a row is not on the spine, no EM session witnesses it, or another live run
    owns the path. An emptied engine-written `W<n>` source leaves the plan. Combines with `note` only, needs
    an emitted run bound to a sizing with a readable plan, and is never rerouted to an executing run; executor
    briefs and commit sets change at the next stage or resume. `outcome["move_widened"] =
    {path, from, to, reason, witness, retired_row}`.
    `requirement` (needs a non-blank `sender`) is a binding requirement from a peer or EM that is not the
    PM's words: it mints the same row, queued revision and live-row legs as `verbatim`, anchored
    `requirement@<UTC> from <sender>` (`ORIGIN_REQUIREMENT`, outside `PM_SOURCED_ORIGINS`), retractable. It
    refuses with `verbatim`, `origin` or `out_of_scope`, and with a blank sender, before any write.
    `revision_kind` (one of `REVISION_KINDS`, else refused) declares what one `note` or `verbatim` on a research
    pipeline run is; it is refused on any other run or beside another act, and omitted it stamps nothing.
    Returns (ledger, run dir, the new row id or None)."""
    if revision_kind is not None:
        from coordinator_core.ops.dispatch_emit.research_requirement_map import REVISION_KINDS

        if revision_kind not in REVISION_KINDS:
            raise LedgerRefused(f"revision_kind {revision_kind!r} is not one of {', '.join(REVISION_KINDS)}")
    as_requirement = requirement is not None
    if as_requirement:
        if not isinstance(requirement, str) or not requirement.strip():
            raise LedgerRefused("requirement must be a non-blank string")
        if isinstance(verbatim, str) and verbatim.strip():
            raise LedgerRefused("requirement and verbatim are two routes: send one of them")
        if not _clean_sender(sender):
            raise LedgerRefused("requirement needs a non-blank `from`: the sender is the row's attribution")
        if origin is not None:
            raise LedgerRefused(f"requirement is not the PM's words: it cannot take origin {origin!r}")
        if out_of_scope:
            raise LedgerRefused("requirement cannot combine with out_of_scope: a ruling out adds no row")
        verbatim = requirement
    text = verbatim.strip() if isinstance(verbatim, str) else ""
    post_ids = [str(i).strip() for i in dict.fromkeys(post_landing) if str(i).strip()]
    move_entry: Optional[dict] = None
    if move_widened is not None:
        move_entry = _validate_move_widened(move_widened)
        if (
            text or out_of_scope or all_of_pm_ask is not None or withhold_paths or release_withhold or credit_chunks or build_only
            or stop_after or retract_note is not None or claim or owned_red or pre_existing or add_paths
            or retract_row is not None or widened or accept_partial or ledger_verdict or base_ref
            or order_rows is not None or origin is not None or exit_criterion is not None or add_writes or park_rows or widen_row
            or unwiden or post_ids
        ):
            raise LedgerRefused("move_widened combines with note only: add_paths, add_writes, widen_row and widened write before it can refuse")
    unwiden_entries: list[dict] = []
    if unwiden:
        for entry in unwiden:
            row_id = entry.get("row") if isinstance(entry, Mapping) else None
            why = entry.get("reason") if isinstance(entry, Mapping) else None
            if not (isinstance(row_id, str) and row_id.strip() and isinstance(why, str) and why.strip()):
                raise LedgerRefused("unwiden must be a list of {row, reason}, both non-empty strings")
            unwiden_entries.append({"row": row_id.strip(), "reason": why.strip()})
        if len({e["row"] for e in unwiden_entries}) != len(unwiden_entries):
            raise LedgerRefused("unwiden names a row twice")
        if (
            text or out_of_scope or all_of_pm_ask is not None or withhold_paths or release_withhold or credit_chunks or build_only
            or stop_after or retract_note is not None or claim or owned_red or pre_existing or add_paths
            or retract_row is not None or widened or accept_partial or ledger_verdict or base_ref
            or order_rows is not None or origin is not None or exit_criterion is not None or add_writes or park_rows or widen_row
            or move_entry is not None or post_ids
        ):
            raise LedgerRefused("unwiden combines with note only: add_paths, add_writes, widen_row and widened write before it can refuse")
    named = [str(i) for i in out_of_scope]
    has_note = isinstance(note, str) and bool(note.strip())
    withheld_entries: list[dict] = []
    if withhold_paths:
        from coordinator_core.ops.dispatch_emit import run_withhold

        try:
            withheld_entries = run_withhold.validate(withhold_paths)
        except ValueError as exc:
            raise LedgerRefused(str(exc)) from exc
    release_entries: list[dict] = []
    if release_withhold:
        from coordinator_core.ops.dispatch_emit import run_withhold

        try:
            release_entries = run_withhold.validate(release_withhold)
        except ValueError as exc:
            raise LedgerRefused(f"release_withhold: {exc}") from exc
        if len({e["path"] for e in release_entries}) != len(release_entries):
            raise LedgerRefused("release_withhold names a path twice")
        if {e["path"] for e in release_entries} & {e["path"] for e in withheld_entries}:
            raise LedgerRefused("release_withhold and withhold_paths name the same path")
    accept_entries: list[dict] = []
    if accept_partial:
        from coordinator_core.ops.dispatch_emit import run_accept_partial

        try:
            accept_entries = run_accept_partial.validate(accept_partial)
        except ValueError as exc:
            raise LedgerRefused(str(exc)) from exc
    park_entries: list[dict] = []
    if park_rows:
        from coordinator_core.ops.dispatch_emit import run_park_rows

        try:
            park_entries = run_park_rows.validate(park_rows)
        except ValueError as exc:
            raise LedgerRefused(str(exc)) from exc
    credit_entries: list[dict] = []
    if credit_chunks:
        from coordinator_core.ops.dispatch_emit import run_credit

        try:
            credit_entries = run_credit.validate(credit_chunks)
        except ValueError as exc:
            raise LedgerRefused(str(exc)) from exc
    order_entries: Optional[list[str]] = None
    if order_rows is not None:
        from coordinator_core.ops.dispatch_emit import run_order

        try:
            order_entries = run_order.validate(order_rows)
        except ValueError as exc:
            raise LedgerRefused(str(exc)) from exc
    red_entries: list[dict] = []
    if owned_red:
        try:
            red_entries = validate_owned_red(owned_red)
        except ValueError as exc:
            raise LedgerRefused(str(exc)) from exc
    pre_entries: list[dict] = []
    if pre_existing:
        try:
            pre_entries = validate_pre_existing(pre_existing)
        except ValueError as exc:
            raise LedgerRefused(str(exc)) from exc
    retraction: Optional[dict] = None
    retract_ref: Optional[tuple[str, str]] = None
    if retract_note is not None:
        from coordinator_core.ops.dispatch_emit import run_notes

        retract_note, retract_ref = _split_note_ref(retract_note)
        try:
            retraction = run_notes.validate_retract(retract_note)
        except ValueError as exc:
            raise LedgerRefused(str(exc)) from exc
    row_retraction: Optional[str] = None
    row_garbage = False
    if retract_row is not None:
        rid = retract_row.get("row_id") if isinstance(retract_row, dict) else None
        why = retract_row.get("reason") if isinstance(retract_row, dict) else None
        if not isinstance(retract_row, dict) or not isinstance(rid, str) or not rid.strip():
            raise LedgerRefused("retract_row must be an object with row_id and reason")
        if not isinstance(why, str) or not why.strip():
            raise LedgerRefused("retract_row.reason is empty")
        if text or named:
            raise LedgerRefused("retract_row cannot combine with verbatim or out_of_scope")
        row_retraction = rid.strip()
        garbage_flag = retract_row.get(GARBAGE_KEY)
        if garbage_flag is not None and not isinstance(garbage_flag, bool):
            raise LedgerRefused(f"retract_row.{GARBAGE_KEY} must be a boolean")
        row_garbage = bool(garbage_flag)
    if text and (envelope := error_envelope_code(text)) is not None:
        raise LedgerRefused(
            f"verbatim is a JSON-RPC error payload (code {envelope}), not a requirement: nothing recorded. "
            "Fix the failed call and resend the words, or send the text as `note`"
        )
    if stop_after is not None and stop_after != STOP_AFTER_PLAN:
        raise LedgerRefused(f"stop_after takes only {STOP_AFTER_PLAN!r}, got {stop_after!r}")
    if base_ref is not None and (not isinstance(base_ref, str) or not base_ref.strip() or base_ref != base_ref.strip() or any(c.isspace() for c in base_ref)):
        raise LedgerRefused(f"base_ref must be a non-blank string without whitespace, got {base_ref!r}")
    ec_text: Optional[str] = None
    if exit_criterion is not None:
        if not isinstance(exit_criterion, str) or not exit_criterion.strip():
            raise LedgerRefused(f"exit_criterion must be a non-blank string, got {exit_criterion!r}")
        ec_text = exit_criterion.strip()
    if (
        not text and all_of_pm_ask is None and not has_note and not withheld_entries and not credit_entries
        and not accept_entries and not red_entries and not pre_entries and not build_only and stop_after is None and retraction is None and not add_paths
        and not widened and row_retraction is None and not ledger_verdict and base_ref is None and order_entries is None
        and not unwiden_entries and ec_text is None and not add_writes and not park_entries and not widen_row
        and not release_entries and move_entry is None and not test_targets and not post_ids
    ):
        raise LedgerRefused(
            "workflow.revise needs a non-empty verbatim, note, all_of_pm_ask, withhold_paths, release_withhold, add_writes, test_targets, widen_row, "
            "accept_partial, park_rows, credit_chunks, order_rows, retract_note, retract_row, unwiden, move_widened, build_only, post_landing, stop_after, base_ref, exit_criterion, ledger_verdict, or a combination"
        )
    if named and not text:
        raise LedgerRefused("out_of_scope needs a non-empty verbatim: the ruling carries its words")
    if overlap := [i for i in post_ids if i in named]:
        raise LedgerRefused(f"post_landing and out_of_scope both name {', '.join(overlap)}: a row cannot be ruled out and owed")
    if origin is not None and origin != PM_ORIGIN_PARAM:
        raise LedgerRefused(f"origin takes only {PM_ORIGIN_PARAM!r}, got {origin!r}")
    if turn is not None and origin is None:
        raise LedgerRefused(f"turn is the citation of origin {PM_ORIGIN_PARAM!r}: send both or neither")
    if origin is not None:
        if not text:
            raise LedgerRefused(f"origin {PM_ORIGIN_PARAM!r} needs a non-empty verbatim: the PM's words are the row")
        if named:
            raise LedgerRefused(f"origin {PM_ORIGIN_PARAM!r} cannot combine with out_of_scope: a ruling out adds no row")
        if not (
            isinstance(turn, Mapping)
            and all(isinstance(turn.get(k), str) and turn[k].strip() for k in ("session", "ts"))
        ):
            raise LedgerRefused(f"origin {PM_ORIGIN_PARAM!r} needs a cited turn {{session, ts}}: the PM's words carry their turn")
    if len(text.encode("utf-8")) > VERBATIM_BYTE_CAP:
        raise LedgerRefused(f"verbatim exceeds {VERBATIM_BYTE_CAP} bytes")
    root = Path(repo_root)
    dir_ = run_dir(root, run_id)
    run = read_run(dir_)
    _refuse_halted_missing_sizing(root, dir_, run_id, run)
    verbatim_only = not (
        named or all_of_pm_ask is not None or withheld_entries or credit_entries or red_entries or pre_entries or build_only
        or stop_after or retraction is not None or row_retraction is not None or claim or accept_entries
        or add_paths or widened or ledger_verdict or base_ref or order_entries is not None or unwiden_entries
        or ec_text is not None or add_writes or park_entries or widen_row or release_entries or move_entry is not None
        or test_targets or post_ids
    )
    if (
        (text or has_note) and str(run_id).startswith("ask-")
        and verbatim_only
    ):
        from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

        ask_stage = read_run_stage(root, run_id) or {}
        warp = ask_stage.get("warp_run")
        if (
            isinstance(warp, str) and warp and warp != run_id and read_run(run_dir(root, warp)) is not None
            and _same_session(ask_stage, read_run_stage(root, warp))
        ):
            if outcome is not None:
                outcome["executing_run"] = warp
            return revise(
                root, warp, verbatim=None if as_requirement else verbatim, requirement=requirement, note=note,
                sender=sender, outcome=outcome, origin=origin, turn=turn, revision_kind=revision_kind,
            )
    if (
        run is not None and isinstance(run.get("sizing_rel"), str) and (text or has_note)
        and verbatim_only and str(run_id).startswith("ask-")
    ):
        from coordinator_core.ops.dispatch_emit import pipeline_run
        from coordinator_core.ops.dispatch_emit.run_token import normalize_sizing_rel

        executing = pipeline_run.executing_run(root, normalize_sizing_rel(root, run["sizing_rel"]))
        if executing is not None:
            if outcome is not None:
                outcome["executing_run"] = executing
            return revise(
                root, executing, verbatim=None if as_requirement else verbatim, requirement=requirement, note=note,
                sender=sender, outcome=outcome, origin=origin, turn=turn, revision_kind=revision_kind,
            )
    if revision_kind is not None:
        from coordinator_core.ops.dispatch_emit import pipeline_run

        if as_requirement or not verbatim_only or bool(text) == has_note:
            raise LedgerRefused("revision_kind declares one revision: send exactly one of note or verbatim, and no other act")
        if run is not None or pipeline_run.emitted_pipeline_run(root, run_id) is None:
            raise LedgerRefused(f"revision_kind is taken only on a research pipeline run, not {run_id!r}")
    if has_note and run is not None:
        _refuse_unhonourable_note(root, run, str(note))
    if post_ids and (run is None or not isinstance(run.get("sizing_rel"), str) or not run["sizing_rel"].strip()):
        raise LedgerRefused("post_landing needs a run bound to a sizing: it stamps register rows")
    if unwiden_entries:
        _unwiden_rows(root, run_id, run, unwiden_entries, outcome)
    if move_entry is not None:
        _move_widened(root, run_id, run, move_entry, outcome)
    admitted, admitted_by = (), None
    if add_writes:
        admitted, admitted_by = _admit_add_writes(root, run_id, run, add_writes)
    supplied_targets, supplied_by = [], None
    if test_targets:
        supplied_targets, supplied_by = _admit_test_targets(root, run, test_targets)
    row_widened, row_widened_by = (), None
    if widen_row:
        row_widened, row_widened_by = _admit_add_writes(root, run_id, run, widen_row, verb="widen_row")
    pipeline_sizing = _live_pipeline_sizing(root, run_id) if add_paths and run is None else None
    _refuse_additions(
        root, dir_, run_id, run if pipeline_sizing is None else {"sizing_rel": pipeline_sizing},
        [*add_paths, *({"row": e["chunk"], "path": e["path"]} for e in (*admitted, *row_widened) if e.get("scope") != "external")], outcome,
        plan_covers_unstaged=pipeline_sizing is not None,
    )
    if post_ids:
        _stamp_post_landing(root, run["sizing_rel"], post_ids)
        if outcome is not None:
            outcome["post_landing"] = post_ids
    if admitted:
        from coordinator_core.ops.dispatch_emit import run_add_writes

        run_add_writes.record(dir_, list(admitted), admitted_by)
        if outcome is not None:
            outcome["add_writes"] = [{**e, "witness": admitted_by} for e in admitted]
    if supplied_targets:
        from coordinator_core.ops.dispatch_emit import run_test_targets

        run_test_targets.record(dir_, supplied_targets, supplied_by)
        if outcome is not None:
            outcome["test_targets"] = [{"path": t, "witness": supplied_by} for t in supplied_targets]
    if row_widened:
        from coordinator_core.ops.dispatch_emit import run_add_writes

        run_add_writes.record_widen_row(dir_, list(row_widened), row_widened_by)
        if outcome is not None:
            outcome["widen_row"] = [{**e, "witness": row_widened_by} for e in row_widened]
    if widened and run is not None:
        _stamp_widened_rows(root, dir_, run_id, run, widened, outcome)
    if add_paths or admitted or row_widened or (widened and run is not None):
        _attribute_widened(root, dir_, run_id, outcome)
    if run is None:
        from coordinator_core.ops.dispatch_emit import pipeline_run
        from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_ID_PREFIX

        script = pipeline_run.emitted_pipeline_run(root, run_id)
        if script is None and str(run_id).startswith(RUN_ID_PREFIX):
            raise LedgerRefused(
                f"research pipeline run {run_id!r} has no emitted receipt: revision not delivered"
            )
        if script is not None:
            pipeline_state = pipeline_run.pipeline_run_state(root, run_id)
            if pipeline_state == "halted":
                from coordinator_core.ops.dispatch_emit import halted_run

                if _resumer_driving(root, run_id, dir_, halted_run) or _fire_driver_proven_live(root, run_id):
                    pipeline_state = "live"
            if pipeline_state == "finished":
                if outcome is None:
                    raise LedgerRefused(f"research pipeline run {run_id!r} is finished: revision not delivered")
                outcome["pipeline_finished"] = True
                outcome["pipeline_sizing"] = _pipeline_script_sizing(script)
                return Ledger((), False), dir_, None
            if (
                named or all_of_pm_ask is not None or withheld_entries or credit_entries or red_entries or pre_entries or build_only
                or stop_after or retraction is not None or claim or accept_entries or base_ref or order_entries is not None
                or ec_text is not None or park_entries or release_entries or as_requirement or post_ids
            ):
                raise LedgerRefused(
                    f"{run_id!r} is a research pipeline run: it takes only a verbatim or note revision, "
                    "not out_of_scope, all_of_pm_ask, withhold_paths, credit_chunks, order_rows, build_only, stop_after, base_ref, "
                    "exit_criterion, retract_note or claim"
                )
            try:
                emitted_text = script.read_text(encoding="utf-8")
            except OSError as exc:
                raise LedgerRefused(f"cannot read the emitted script of research pipeline run {run_id!r}: {exc}") from exc
            if not pipeline_run.reads_revisions(emitted_text):
                raise LedgerRefused(
                    f"research pipeline run {run_id!r} was emitted by a script that predates revision delivery: "
                    "its stages read no revisions file; re-fire it to take a revision"
                )
            if has_note and len(str(note).encode("utf-8")) > VERBATIM_BYTE_CAP:
                raise LedgerRefused(f"note exceeds {VERBATIM_BYTE_CAP} bytes")
            if any(pipeline_run.asks_peer_relay(t) for t in (text, str(note) if has_note else "")):
                raise LedgerRefused(
                    f"stages cannot message peers: research pipeline run {run_id!r} has no SendMessage, so a "
                    "revision asking a stage to relay to a peer would be dropped; not delivered. "
                    "Relay from your own session when the run closes."
                )
            who = _clean_sender(sender) or "em"
            mailed: list[str] = []
            unreached: list[str] = []
            for body, kind in ((text, "verbatim"), (str(note) if has_note else "", "note")):
                if not body:
                    continue
                pipeline_run.append_revision(root, run_id, body, who, kind, revision_kind=revision_kind)
                if outcome is not None:
                    outcome["pipeline_revision_appended"] = True
                    gaps = _record_revision_gap(root, run_id, body, revision_kind)
                    if gaps is not None:
                        outcome["unassigned_requirements"] = gaps
                if pipeline_state == "halted":
                    continue
                got, missed = pipeline_run.mail_revision(root, run_id, body, who, kind)
                mailed += [s for s in got if s not in mailed]
                unreached += [s for s in missed if s not in unreached]
            if outcome is not None and pipeline_state == "halted":
                outcome["pipeline_kept_for_refire"] = True
                outcome["pipeline_sizing"] = _pipeline_script_sizing(script)
            if outcome is not None:
                outcome["mailed_stages"], outcome["unreached_stages"] = mailed, unreached
                outcome["pipeline_revisions"] = pipeline_run.revisions_rel(run_id)
            return Ledger((), False), dir_, None
        blitz_script, blitz_revisions = _blitz_run_paths(root, run_id)
        if blitz_script is not None and blitz_revisions is not None:
            if (
                named or all_of_pm_ask is not None or withheld_entries or credit_entries or red_entries or pre_entries or build_only
                or stop_after or retraction is not None or claim or accept_entries or base_ref or order_entries is not None
                or ec_text is not None or park_entries or release_entries or as_requirement or post_ids
            ):
                raise LedgerRefused(
                    f"{run_id!r} is a bug-blitz run: it takes only a verbatim or note revision, "
                    "not out_of_scope, all_of_pm_ask, withhold_paths, credit_chunks, order_rows, build_only, stop_after, base_ref, "
                    "exit_criterion, retract_note or claim"
                )
            try:
                blitz_text = blitz_script.read_text(encoding="utf-8")
            except OSError as exc:
                raise LedgerRefused(f"cannot read the emitted script of bug-blitz run {run_id!r}: {exc}") from exc
            if not pipeline_run.reads_revisions(blitz_text):
                raise LedgerRefused(
                    f"bug-blitz run {run_id!r} was emitted by a script that predates revision delivery: "
                    "its stages read no revisions file; re-fire it to take a revision"
                )
            if has_note and len(str(note).encode("utf-8")) > VERBATIM_BYTE_CAP:
                raise LedgerRefused(f"note exceeds {VERBATIM_BYTE_CAP} bytes")
            if any(pipeline_run.asks_peer_relay(t) for t in (text, str(note) if has_note else "")):
                raise LedgerRefused(
                    f"stages cannot message peers: bug-blitz run {run_id!r} has no SendMessage, so a "
                    "revision asking a stage to relay to a peer would be dropped; not delivered. "
                    "Relay from your own session when the run closes."
                )
            who = _clean_sender(sender) or "em"
            for body, kind in ((text, "verbatim"), (str(note) if has_note else "", "note")):
                if body:
                    pipeline_run.append_revision(root, run_id, body, who, kind, rel=blitz_revisions)
            if outcome is not None:
                outcome["mailed_stages"], outcome["unreached_stages"] = [], []
                outcome["pipeline_revisions"] = blitz_revisions
                outcome["pipeline_revision_appended"] = bool(text or has_note)
            return Ledger((), False), dir_, None
        if (
            named or all_of_pm_ask is not None or withheld_entries or credit_entries or red_entries or pre_entries or build_only
            or stop_after or retraction is not None or row_retraction is not None or accept_entries or base_ref
            or order_entries is not None or ec_text is not None or park_entries or release_entries or post_ids
        ):
            raise LedgerRefused(
                f"no ledger-bearing run {run_id!r} under {RECORD_DIR_ROOT}: emit it first "
                "(a held run takes only a verbatim or note revision)"
            )
        if not text and not has_note:
            return Ledger((), False), dir_, None
        if not _run_is_minted(root, run_id):
            raise LedgerRefused(
                f"unknown run {run_id!r}: no engine-minted parent record under scratch/warp lists it, "
                "no run token is minted for it and no defer-params spill names it "
                "(check the run id); nothing was held"
            )
        from coordinator_core.atomic_append import append_line

        if has_note:
            if len(str(note).encode("utf-8")) > VERBATIM_BYTE_CAP:
                raise LedgerRefused(f"note exceeds {VERBATIM_BYTE_CAP} bytes")
            dir_.mkdir(parents=True, exist_ok=True)
            conflicts = _note_canvas_conflicts(root, dir_, None, note)
            append_line(dir_ / NOTES_FILE, _noted_line(note, conflicts))
            declare_write(dir_ / NOTES_FILE)
            if outcome is not None:
                outcome["note_queued"] = True
                if conflicts:
                    outcome["canvas_conflicts"] = conflicts
            if not text:
                return Ledger((), False), dir_, None
        for n, queued_entry in enumerate(_inbox(dir_)):
            if queued_entry["text"].strip() == text:
                return _queued_ledger(dir_, False), dir_, f"Q{n + 1}"
        dir_.mkdir(parents=True, exist_ok=True)
        entry = {"text": text, "at": _now()}
        if _clean_sender(sender):
            entry["from"] = _clean_sender(sender)
        if as_requirement:
            entry["kind"] = ORIGIN_REQUIREMENT
        append_line(dir_ / INBOX_FILE, (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8"))
        declare_write(dir_ / INBOX_FILE)
        queued = _queued_ledger(dir_, False)
        return queued, dir_, f"Q{len(queued.items)}"
    if retraction is not None:
        from coordinator_core.ops.dispatch_emit import run_notes

        retract_target = _note_to_retract(root, run_id, retraction["note_id"], retract_ref)
    if order_entries:
        spine = {str(r.get("id")) for r in _spine_view(root, run.get("sizing_rel")) if isinstance(r, Mapping)}
        absent = [c for c in order_entries if c not in spine]
        if absent and len(absent) == len(order_entries):
            raise LedgerRefused(
                f"order_rows names {', '.join(absent)}: not a row of the run's plan spine"
                + ("" if spine else " (the run's sizing names no readable plan spine)")
            )
        if absent:
            order_entries = [c for c in order_entries if c in spine]
            if outcome is not None:
                outcome["order_refused"] = absent
    release_dirs: list[Path] = []
    if release_entries:
        from coordinator_core.ops.dispatch_emit import run_withhold

        release_dirs = run_withhold.lineage_dirs(root, run_id)
        live = run_withhold.read(release_dirs)
        missing = [e["path"] for e in release_entries if e["path"] not in live]
        if missing:
            raise LedgerRefused(
                f"release_withhold names {', '.join(missing)}: not currently withheld by {run_id!r} or its predecessors; nothing written"
            )
    if stop_after:
        xs_why = _xs_stop_after_refusal(root, dir_, run, stop_after)
        if xs_why:
            raise LedgerRefused(xs_why)
    successor_id: Optional[str] = None
    if stop_after and (dir_ / "manifest.json").exists():
        successor_id = _mint_parked_successor(root, run_id, run, dir_, sender)
        if outcome is not None:
            outcome["parked_successor"] = successor_id
    if withheld_entries:
        outside = paths_outside_footprint(root, dir_, run.get("sizing_rel"), [e["path"] for e in withheld_entries])
        refused_outside = _widen_or_record(
            root, dir_, run, run_id, outside,
            "withhold_paths: " + "; ".join(f"{e['path']} ({e.get('reason', '')})" for e in withheld_entries), outcome,
        )
        if refused_outside:
            raise LedgerRefused(_footprint_route(run_id, refused_outside))
    verbatim_uncovered = _note_uncovered_paths(root, dir_, run, text) if text and not named else []
    verbatim_uncovered = _widen_or_record(root, dir_, run, run_id, verbatim_uncovered, text, outcome)
    if verbatim_uncovered:
        if outcome is None:
            raise LedgerRefused(_footprint_route(run_id, verbatim_uncovered))
        outcome["verbatim_refused"] = {"paths": verbatim_uncovered, "reason": _footprint_route(run_id, verbatim_uncovered)}
    if named and not run.get("sizing_rel"):
        raise LedgerRefused("out_of_scope needs a bound sizing: the run has no register yet")
    claim_plan: Optional[tuple[str, Path]] = None
    if claim:
        if not text:
            raise LedgerRefused(f"{CLAIM_PARAM} needs a non-empty verbatim: the ruling is the row it mints")
        if named:
            raise LedgerRefused(f"{CLAIM_PARAM} cannot combine with out_of_scope: a ruling out adds no row")
        if not run.get("sizing_rel"):
            raise LedgerRefused(f"{CLAIM_PARAM} needs a run bound to a sizing")
        claim_plan = _claiming_plan(root, run["sizing_rel"])
    if row_retraction is not None:
        if not run.get("sizing_rel"):
            raise LedgerRefused("retract_row needs a run bound to a sizing: a queued revision holds no row yet")
        _, plan_path, _ = _sizing_plan(root, run["sizing_rel"])
        if plan_path is not None and not row_garbage:
            from coordinator_core.ops.dispatch_emit import revise_absorb

            plan_text = plan_path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
            _, planned = rr.plan_claims(revise_absorb._plan_fm(plan_text))
            if row_retraction in planned:
                raise LedgerRefused(f"retract_row {row_retraction} is claimed by the plan's register_claims: release the claim first")
    if build_only and not run.get("sizing_rel"):
        raise LedgerRefused(
            "build_only needs a run bound to a sizing: close the research with research.close and `sizing`"
        )
    if ec_text is not None:
        if not isinstance(run.get("sizing_rel"), str) or not run["sizing_rel"].strip():
            raise LedgerRefused("exit_criterion needs a run bound to a sizing")
        if not _sizing_path(root, run["sizing_rel"]).is_file():
            raise LedgerRefused(f"exit_criterion needs a readable bound sizing at {run['sizing_rel']}")
    if build_only:
        from coordinator_core.ops._research_sizing import ResearchSizingRefused, drop_research_block

        try:
            dropped = drop_research_block(root, run["sizing_rel"]) is not None
        except ResearchSizingRefused as exc:
            raise LedgerRefused(str(exc)) from exc
        if outcome is not None:
            outcome["research_dropped"] = dropped
    withhold ={"ids": named, "run_id": run_id, "verbatim": text} if named else None
    if all_of_pm_ask is not None:
        run = {**run, "all_of_pm_ask": bool(all_of_pm_ask), ALL_OF_AT_FIELD: _all_of_stamp()}
        _write_run(dir_, run)
        declare_write(dir_ / RUN_FILE)
        for pid, prior in _predecessors(root, run_id, run):
            pdir = run_dir(root, pid)
            _write_run(pdir, {**prior, "all_of_pm_ask": run["all_of_pm_ask"], ALL_OF_AT_FIELD: run[ALL_OF_AT_FIELD]})
            declare_write(pdir / RUN_FILE)
            if prior.get("all_of_pm_ask") != run["all_of_pm_ask"] and _write_view(root, pdir, pid) is not None:
                declare_write(pdir / LEDGER_VIEW_FILE)
    added: Optional[str] = None
    if stop_after and successor_id is None:
        from coordinator_core.ops.dispatch_emit.ask_contract import write_stop_after_marker

        write_stop_after_marker(dir_, stop_after, sender)
        declare_write(dir_ / STOP_AFTER_FILE)
    if base_ref:
        from coordinator_core.ops.dispatch_emit.ask_contract import write_base_ref_marker

        write_base_ref_marker(dir_, base_ref, sender)
        declare_write(dir_ / BASE_REF_FILE)
    if ec_text is not None:
        _revise_exit_criterion(root, run["sizing_rel"], ec_text, outcome)
    if has_note:
        from coordinator_core.atomic_append import append_line

        conflicts = _note_canvas_conflicts(
            root, dir_, run.get("sizing_rel") if isinstance(run.get("sizing_rel"), str) else None, note
        )
        append_line(dir_ / NOTES_FILE, _noted_line(note, conflicts))
        declare_write(dir_ / NOTES_FILE)
        if conflicts and outcome is not None:
            outcome["canvas_conflicts"] = conflicts
        if outcome is not None:
            note_uncovered = _note_uncovered_paths(root, dir_, run, str(note))
            if note_uncovered:
                outcome["note_uncovered"] = {
                    "paths": note_uncovered,
                    "reason": f"note does not widen; resend with add_paths: {json.dumps(note_uncovered)}",
                }
    if retraction is not None:
        _retract_everywhere(root, run_id, retract_target, retraction["reason"], _clean_sender(sender))
    if withheld_entries:
        run_withhold.record(dir_, withheld_entries, _now())
        if outcome is not None:
            outcome.update(_park_reevaluation(root, run_id))
    if release_entries:
        run_withhold.release(dir_, release_entries, _now(), release_dirs)
        if outcome is not None:
            outcome["release_withhold"] = [e["path"] for e in release_entries]
    if accept_entries:
        run_accept_partial.record(dir_, accept_entries, _now())
    if park_entries:
        from coordinator_core.ops.dispatch_emit import run_park_rows

        run_park_rows.record(dir_, park_entries, _now())
    if credit_entries:
        run_credit.record(dir_, credit_entries, _now())
    if order_entries is not None:
        from coordinator_core.ops.dispatch_emit import run_order

        run_order.record(dir_, order_entries, _now())
    if red_entries:
        from coordinator_core.atomic_append import append_line

        for e in red_entries:
            append_line(dir_ / OWNED_RED_FILE, (json.dumps({**e, "at": _now()}, ensure_ascii=False) + "\n").encode("utf-8"))
        declare_write(dir_ / OWNED_RED_FILE)
    if pre_entries:
        from coordinator_core.atomic_append import append_line
        from coordinator_core.ops.pre_existing_ruling import PRE_EXISTING_FILE

        for e in pre_entries:
            append_line(dir_ / PRE_EXISTING_FILE, (json.dumps({**e, "at": _now()}, ensure_ascii=False) + "\n").encode("utf-8"))
        declare_write(dir_ / PRE_EXISTING_FILE)
    if row_retraction is not None:
        _append_rows(root, run["sizing_rel"], [], retract_row=row_retraction, garbage=row_garbage)
        if row_garbage:
            _release_garbage_claim(root, run["sizing_rel"], row_retraction)
    if named:
        _append_rows(root, run["sizing_rel"], [], withhold=withhold)
    elif text and not (outcome or {}).get("verbatim_refused"):
        at = _now()
        if run.get("sizing_rel"):
            reused: dict = {}
            rows = _append_rows(
                root, run["sizing_rel"], [(text, _requirement_anchor(at, sender) if as_requirement else ORIGIN_PM_VERBATIMS if origin else _revision_anchor(at, sender))],
                withhold=withhold, reuse=reused,
            )
            added = reused.get("id") or (str(rows[-1].get(rr.ROW_ID)) if rows else None)
            # A `pm_verbatims` anchor holds no time, so the run folder keeps it.
            arrived = reused.get("at") if reused.get("id") else (at if origin else None)
            if added and arrived:
                from coordinator_core.atomic_append import append_line

                line = json.dumps({"id": added, "at": arrived}, ensure_ascii=False) + "\n"
                append_line(dir_ / ROW_ARRIVALS_FILE, line.encode("utf-8"))
                declare_write(dir_ / ROW_ARRIVALS_FILE)
            if claim_plan is not None and added:
                _claim_ruling(root, run["sizing_rel"], claim_plan, run_id, added)
                if outcome is not None:
                    outcome["claimed"] = [added]
            if added:
                _bind_to_named_rows(root, run["sizing_rel"], claim_plan, run_id, added, text, outcome)
        else:
            from coordinator_core.atomic_append import append_line

            who = _clean_sender(sender)
            queued_at = next((n for n, e in enumerate(_inbox(dir_)) if e["text"].strip() == text), None)
            if queued_at is None:
                entry = {
                    "text": text, "at": at, **({"from": who} if who else {}),
                    **({"kind": ORIGIN_REQUIREMENT} if as_requirement else {}),
                    **({"origin": origin, "turn": dict(turn)} if origin else {}),
                }
                append_line(dir_ / INBOX_FILE, (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8"))
                declare_write(dir_ / INBOX_FILE)
                queued_at = len(_inbox(dir_)) - 1
            added = f"Q{queued_at + 1}"
    ledger = _write_view(root, dir_, run_id)
    if ledger is not None:
        declare_write(dir_ / LEDGER_VIEW_FILE)
    if has_note or retraction is not None:
        _refresh_successor_view(root, run_id)
    return ledger or Ledger((), bool(run.get("all_of_pm_ask"))), dir_, added


def _stamp_post_landing(root: Path, sizing_rel: str, ids: Sequence[str]) -> None:
    """Stamp `proof_class: post_landing` on each register row of `ids` in one register write; LedgerRefused,
    nothing written, on an unknown id, a closed (met/waived) row or a design-conformance row."""
    from coordinator_core.locked_write import MutateAbort

    def edit(rows: list[dict]) -> list[dict]:
        by_id = {str(r.get(rr.ROW_ID)): r for r in rows}
        unknown = [i for i in ids if i not in by_id]
        if unknown:
            raise MutateAbort(f"post_landing names no register row: {', '.join(unknown)}")
        for rid in ids:
            row = by_id[rid]
            if row.get(rr.ROW_STATUS) in (rr.STATUS_MET, rr.STATUS_WAIVED):
                raise MutateAbort(f"post_landing names a row already {row.get(rr.ROW_STATUS)}: {rid}")
            if _is_design(row.get(rr.ROW_ANCHOR)):
                raise MutateAbort(f"post_landing names design-conformance row {rid}: it is met only on its evidence")
            row[rr.ROW_PROOF_CLASS] = rr.PROOF_POST_LANDING
        return rows

    _mutate_register(root, sizing_rel, edit)


def _refresh_successor_view(root: Path, run_id: str) -> None:
    """Re-render the requirements view of the successor `run_id`'s halt marker names, so a note landing
    after the mint reaches it; reads the marker only, never scans record dirs; never raises."""
    try:
        from coordinator_core.ops.dispatch_emit import halted_run

        marker = halted_run._read(run_dir(root, run_id)) or {}
        evidence = marker.get(halted_run.SUPERSEDED_EVIDENCE_FIELD)
        successor = evidence.get("successor") if isinstance(evidence, dict) else None
        if not isinstance(successor, str) or not safe_id(successor) or successor == run_id:
            return
        sdir = run_dir(root, successor)
        srun = read_run(sdir) or {}
        if srun.get(PREDECESSOR_FIELD) != run_id:
            return
        if _write_view(root, sdir, successor) is not None:
            declare_write(sdir / LEDGER_VIEW_FILE)
    except (OSError, ValueError, LedgerRefused):
        return


def _revise_exit_criterion(root: Path, sizing_rel: str, text: str, outcome: Optional[dict]) -> None:
    """Update `exit_criterion.statement` on `sizing_rel` (preserving existing dict fields or
    creating `{statement, accepted: None}`) and, when a bound plan under `docs/plans` carries
    `prime_exit_criterion`, update its `statement` as well."""
    import yaml

    from coordinator_core.frontmatter.primitives import rebuild, split_frontmatter, write_fm_nested_field
    from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw

    def _block(mapping: Mapping) -> str:
        dumped = yaml.safe_dump(
            dict(mapping), default_flow_style=False, sort_keys=False, allow_unicode=True, width=100000
        )
        return "".join(f"  {line}\n" for line in dumped.rstrip("\n").split("\n"))

    sizing_path = _sizing_path(root, sizing_rel)

    def mutate_sizing(old: str) -> str:
        crlf = "\r\n" in old
        norm = old.replace("\r\n", "\n")
        try:
            doc = _yaml_safe_load(norm)
        except yaml.YAMLError as exc:
            raise MutateAbort(f"cannot parse {sizing_rel}: {exc}") from exc
        if not isinstance(doc, dict):
            raise MutateAbort(f"{sizing_rel} is not a YAML mapping")
        existing = doc.get("exit_criterion")
        updated = dict(existing) if isinstance(existing, Mapping) else {"accepted": None}
        updated["statement"] = text
        new = write_fm_nested_field(norm, "exit_criterion", _block(updated))
        return new.replace("\n", "\r\n") if crlf else new

    try:
        locked_rmw(sizing_path, mutate_sizing, repo_root=root)
    except (OSError, FileNotFoundError) as exc:
        raise LedgerRefused(f"cannot read bound sizing {sizing_rel}: {exc}") from exc
    except MutateAbort as exc:
        raise LedgerRefused(str(exc.args[0]) if exc.args else f"cannot update {sizing_rel}") from exc
    except LockTimeout as exc:
        raise LedgerRefused(f"timed out waiting for lock on {sizing_rel}: {exc}") from exc
    declare_write(sizing_path)

    _, plan_path, _ = _sizing_plan(root, sizing_rel)
    if plan_path is not None:
        def mutate_plan(old_plan: str) -> str:
            crlf = "\r\n" in old_plan
            norm_plan = old_plan.replace("\r\n", "\n")
            split = split_frontmatter(norm_plan)
            if split is None:
                return old_plan
            try:
                fm = _yaml_safe_load(split.fm_text)
            except yaml.YAMLError:
                return old_plan
            if not isinstance(fm, dict):
                return old_plan
            pec = fm.get("prime_exit_criterion")
            if isinstance(pec, Mapping):
                updated_pec = {**pec, "statement": text}
            elif isinstance(pec, str):
                updated_pec = {"statement": text}
            else:
                return old_plan
            new_fm = write_fm_nested_field(split.fm_text, "prime_exit_criterion", _block(updated_pec))
            new_plan = rebuild(split, new_fm)
            return new_plan.replace("\n", "\r\n") if crlf else new_plan

        try:
            locked_rmw(plan_path, mutate_plan, repo_root=root)
            declare_write(plan_path)
        except (OSError, LockTimeout, MutateAbort) as exc:
            raise LedgerRefused(f"cannot update bound plan {plan_path}: {exc}") from exc

    if outcome is not None:
        outcome["exit_criterion"] = text


def _claiming_plan(root: Path, sizing_rel: str) -> tuple[str, Path]:
    """`(plan_rel, plan path)` of the plan the sizing's `plan:` edge names, when its
    `register_claims.sizing` is that sizing; LedgerRefused otherwise. File reads only."""
    from coordinator_core.roadmap.prep_gate import plan_frontmatter

    edge, plan, _ = _sizing_plan(root, sizing_rel)
    if plan is None or edge is None:
        raise LedgerRefused(f"{CLAIM_PARAM} needs {sizing_rel} to name a readable plan under docs/plans")
    claims = plan_frontmatter(plan.read_text(encoding="utf-8", errors="replace")).get("register_claims")
    if not isinstance(claims, dict) or claims.get("sizing") != sizing_rel or not isinstance(claims.get("rows"), list):
        raise LedgerRefused(f"{CLAIM_PARAM} needs {edge} register_claims to name {sizing_rel}")
    return edge, plan


def _bind_to_named_rows(
    root: Path, sizing_rel: str, claim_plan: Optional[tuple[str, Path]], run_id: str, row_id: str, text: str,
    outcome: Optional[dict],
) -> None:
    """Bind the minted `row_id` to the live plan-spine rows `text` names by id: it joins their
    `register_rows` and the plan's `register_claims.rows`, so no row of the revision stays unclaimed.
    Best effort: a plan that cannot take the claim leaves the row unclaimed and the reply's
    `unclaimed_rows` warning stands and `outcome["claim_stranded"]` makes the reply's warning name the
    stranded row; nothing is refused. `outcome["claimed"]` receives `[row_id]`."""
    named = [
        r for r in _plan_rows(root, sizing_rel)
        if isinstance(r, Mapping) and r.get("id") and r.get("disposition") not in rr._NON_CLAIMING_DISPOSITIONS
        and re.search(rf"(?<![\w-]){re.escape(str(r['id']))}(?![\w-])", text)
    ]
    if not named:
        return
    from coordinator_core.ops import plan_tasks_mutate

    try:
        plan = claim_plan or _claiming_plan(root, sizing_rel)
        updates = [
            {"id": str(r["id"]), "register_rows": [*(r.get("register_rows") or []), row_id]}
            for r in named if row_id not in (r.get("register_rows") or [])
        ]
        if updates and not plan_tasks_mutate._stamp(plan[0], updates, root, root).get("applied"):
            return
        if claim_plan is None:
            _claim_ruling(root, sizing_rel, plan, run_id, row_id, ruled=False)
    except (LedgerRefused, OSError) as exc:
        if outcome is not None:
            outcome["claim_stranded"] = str(exc) if row_id in str(exc) else f"row {row_id} was minted but not claimed: {exc}"
        return
    if outcome is not None:
        outcome["claimed"] = [row_id]


def _claim_ruling(
    root: Path, sizing_rel: str, plan: tuple[str, Path], run_id: str, row_id: str, ruled: bool = True,
) -> None:
    """Claim the freshly minted `row_id` on `plan` (rows + pin, one `locked_rmw`, CRLF kept) and, when
    `ruled`, add it to `ruled` on the plan's ledger-halt pointer. A failure names the minted row so
    `plan.claim_register_rows` can finish the claim."""
    import dataclasses

    from coordinator_core.locked_write import LockTimeout, locked_rmw
    from coordinator_core.ops.dispatch_emit import revise_absorb
    from coordinator_core.ops.dispatch_emit.ask_contract import (
        LEDGER_HALT_KIND, ledger_halt_path, read_ledger_halt, write_ledger_halt,
    )

    plan_rel, plan_path = plan
    stranded = f"row {row_id} was minted but not claimed on {plan_rel}: claim it with plan.claim_register_rows"
    try:
        register = rr.read_register(_sizing_path(root, sizing_rel).read_text(encoding="utf-8"))
        if register is None:
            raise LedgerRefused(f"{sizing_rel} carries no requirement_register; {stranded}")
        crlf = b"\r\n" in plan_path.read_bytes()

        def mutate(old_text: str) -> str:
            _, now_claimed = rr.plan_claims(revise_absorb._plan_fm(old_text.replace("\r\n", "\n")))
            if row_id in now_claimed:
                return old_text
            try:
                new_text = revise_absorb._claim_rows_text(old_text, [row_id], register)
            except ValueError as exc:
                raise MutateAbort(str(exc)) from exc
            return new_text.replace("\n", "\r\n") if crlf else new_text

        locked_rmw(plan_path, mutate, repo_root=root)
    except (OSError, LockTimeout, MutateAbort) as exc:
        raise LedgerRefused(f"{exc}; {stranded}") from exc
    declare_write(plan_path)
    if not ruled:
        return
    pointer = ledger_halt_path(root, plan_rel)
    halt = read_ledger_halt(pointer)
    if halt is not None and halt.halted == LEDGER_HALT_KIND and halt.sizing_rel == sizing_rel and row_id not in halt.ruled:
        write_ledger_halt(pointer, dataclasses.replace(halt, ruled=(*halt.ruled, row_id)))
        declare_write(pointer)


def _release_rows_text(plan_text: str, row_id: str, register: rr.Register) -> str:
    """`plan_text` with `row_id` removed from `register_claims.rows` (one flow-style line) and the
    pins recomputed; the text unchanged when the plan does not claim it."""
    import yaml

    from coordinator_core.ops.dispatch_emit import revise_absorb

    nl = "\r\n" if "\r\n" in plan_text else "\n"
    lines = plan_text.splitlines(keepends=True)
    if not lines or lines[0].rstrip("\r\n") != "---":
        raise ValueError("plan has no frontmatter")
    fm_end = next((i for i in range(1, len(lines)) if lines[i].rstrip("\r\n") == "---"), None)
    if fm_end is None:
        raise ValueError("plan frontmatter is not closed")
    claims = (yaml.safe_load("".join(lines[1:fm_end])) or {}).get("register_claims")
    if not isinstance(claims, dict):
        return plan_text
    current = [str(i) for i in (claims.get(rr.ROWS_KEY) or [])]
    if row_id not in current:
        return plan_text
    head = next(
        (i for i in range(1, fm_end) if re.match(r"register_claims:\s*(#.*)?$", lines[i].rstrip("\r\n"))), None
    )
    if head is None:
        raise ValueError("register_claims is not a block mapping")
    claims_end = rr._sub_block_end(lines, head, fm_end)
    child = next((rr._indent_of(lines[i]) for i in range(head + 1, claims_end) if lines[i].strip()), 2)
    key_re = re.compile(r"^ {%d}rows:" % child)
    at = next((i for i in range(head + 1, claims_end) if key_re.match(lines[i])), None)
    if at is None:
        raise ValueError("register_claims carries no rows key")
    kept = [i for i in current if i != row_id]
    lines[at:rr._sub_block_end(lines, at, claims_end)] = [f"{' ' * child}{rr.ROWS_KEY}: {json.dumps(kept)}{nl}"]
    new_text, _ = rr.repin_plan_text("".join(lines), register)
    return new_text


def _release_garbage_claim(root: Path, sizing_rel: str, row_id: str) -> None:
    """Strip the dropped `row_id` from the sizing plan's `register_claims.rows` and pins and from every
    spine row's `register_rows`, so the plan names no dead register row. A plan that cannot take the
    release refuses, naming the dropped row."""
    from coordinator_core.locked_write import LockTimeout, locked_rmw
    from coordinator_core.ops import plan_tasks_mutate

    plan_rel, plan_path, _ = _sizing_plan(root, sizing_rel)
    if plan_path is None or plan_rel is None:
        return
    stranded = f"row {row_id} was dropped but {plan_rel} still names it: remove it from register_claims.rows"
    try:
        register = rr.read_register(_sizing_path(root, sizing_rel).read_text(encoding="utf-8"))
        if register is None:
            return
        crlf = b"\r\n" in plan_path.read_bytes()

        def mutate(old_text: str) -> str:
            try:
                new_text = _release_rows_text(old_text.replace("\r\n", "\n"), row_id, register)
            except ValueError as exc:
                raise MutateAbort(str(exc)) from exc
            return new_text.replace("\n", "\r\n") if crlf else new_text

        locked_rmw(plan_path, mutate, repo_root=root)
        updates = [
            {"id": str(r["id"]), "register_rows": [i for i in r["register_rows"] if i != row_id]}
            for r in _plan_rows(root, sizing_rel)
            if isinstance(r, Mapping) and r.get("id") and isinstance(r.get("register_rows"), list)
            and row_id in r["register_rows"]
        ]
        if updates:
            plan_tasks_mutate._stamp(plan_rel, updates, root, root)
    except (OSError, LockTimeout, MutateAbort) as exc:
        raise LedgerRefused(f"{exc}; {stranded}") from exc
    declare_write(plan_path)


def has_explicit_owed_by(row: Mapping) -> bool:
    """Whether the verdict supplies ownership, including a malformed non-empty value."""
    owner = row.get("owed_by")
    return owner is not None and owner != "" and owner != []


def normalize_verdict(verdict: object) -> object:
    """A copy of `verdict` in which every `not_met` item whose non-empty `remaining` list holds only
    `POST_COMMIT_ACTS` (commit, sha_reply, sha_memo, baton_archive, plan_implemented, bug_close) reads
    `post_commit` with those acts; explicit ownership keeps met and post_commit items not_met."""
    items = verdict.get("items") if isinstance(verdict, Mapping) else None
    if not isinstance(items, list):
        return verdict
    out = []
    for item in items:
        remaining = item.get("remaining") if isinstance(item, Mapping) else None
        if isinstance(item, Mapping) and has_explicit_owed_by(item):
            if item.get("status") in ("met", "post_commit"):
                item = {**item, "status": "not_met"}
        elif (
            isinstance(item, Mapping) and item.get("status") == "not_met"
            and isinstance(remaining, list) and remaining
            and all(isinstance(a, str) and a in POST_COMMIT_ACTS for a in remaining)
        ):
            item = {**item, "status": "post_commit", "post_commit_acts": list(remaining)}
        out.append(item)
    return {**verdict, "items": out}


HAND_BUILT_REASON = (
    "acceptance evidence hand-built its fixture; add a test through the production entry point "
    "the requirement names"
)


# A bare numeric return value is checkable without interpreting units, ranges or prose.
_RETURN_NUMBER = r"[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
_EXACT_RETURN = re.compile(r"\bmust return (" + _RETURN_NUMBER + r")\s*[.!]?\s*$", re.I)


def exact_return(item: Item) -> Optional[str]:
    if not rr.pm_obligation(item.anchor):
        return None
    match = _EXACT_RETURN.search(item.text)
    return match.group(1) if match else None


def matches_return(expected: str, value: object) -> bool:
    observed = str(value).strip()
    try:
        return bool(re.fullmatch(_RETURN_NUMBER, observed)) and Decimal(observed) == Decimal(expected)
    except InvalidOperation:
        return False


def _return_value_refusal(item: Item, row: Mapping) -> Optional[str]:
    expected = exact_return(item)
    if expected is None or matches_return(expected, row.get("observed")):
        return None
    return f"public caller must return {expected}; recorded result: {str(row.get('observed'))[:160]}"


def _hand_built(row: Mapping) -> bool:
    return row.get(rr.JUDGE_EVIDENCE_ENTRY_POINT) == rr.EVIDENCE_HAND_BUILT


def _names_evidence(row: Mapping) -> bool:
    """True when a verdict item names `met_by` (string or list) or `evidence` with non-blank text."""
    met_by = row.get("met_by")
    if isinstance(met_by, str):
        met_by = [met_by]
    if any(isinstance(m, str) and m.strip() for m in met_by or ()):
        return True
    evidence = row.get(EVIDENCE_KEY)
    return isinstance(evidence, str) and bool(evidence.strip())


def _roots_read(row: Mapping) -> list[str]:
    value = row.get("root_read")
    if isinstance(value, str):
        value = [value]
    return [v for v in value or [] if isinstance(v, str) and v.strip()]


#: A `not_met` verdict that names no remaining line states no gap, so it is judged on its evidence.
NOT_MET_NO_REMAINING_REASON = "not_met names no remaining line"


def not_met_without_remaining(row: Mapping) -> bool:
    """True when `row` is `not_met` and its `remaining` is absent or holds no non-blank line."""
    if row.get("status") != "not_met":
        return False
    remaining = row.get("remaining")
    if isinstance(remaining, str):
        remaining = [remaining]
    if not isinstance(remaining, (list, tuple)):
        return True
    return not any(isinstance(r, str) and r.strip() for r in remaining)


def _no_remaining_evidence(row: Mapping) -> bool:
    evidence = row.get(EVIDENCE_KEY)
    return (isinstance(evidence, str) and bool(evidence.strip())) or bool(_roots_read(row))


def _names_root(entry: str, owed: str) -> bool:
    """True when `entry` is the root `owed`, or opens with it and continues only past a
    non-path character (`<root> (read-only)`); `<root>-old` and `<root>/sub` are other paths."""
    from coordinator_core.win_portability import same_path

    if same_path(entry, owed):
        return True

    def fold(text: str) -> str:
        return os.path.normcase(text.strip()).replace("\\", "/")

    head, want = fold(entry), fold(owed).rstrip("/")
    if not want or not head.startswith(want):
        return False
    rest = head[len(want):]
    return not rest or not (rest[0].isalnum() or rest[0] in "_-./")


def _misrouted(row: Mapping, owed: str) -> Optional[str]:
    """The failure reason when `row` (met/not_met/post_commit) did not name the engine root `owed`."""
    read = _roots_read(row)
    if owed and any(_names_root(r, owed) for r in read):
        return None
    return f"judged at {', '.join(read) or 'no root named'}, owed the engine root {owed or '(unresolved)'}"


CRITERION_ITEM_ID = "criterion"


def _criterion_credited(plan_text: Optional[str]) -> frozenset[str]:
    """Register-row ids the plan maps to the work its exit criterion judges: the live spine rows'
    `register_rows` and the frontmatter `register_claims.rows`. Empty without a plan text."""
    if not plan_text:
        return frozenset()
    from coordinator_core.ops.dispatch_emit import revise_absorb

    text = plan_text.replace("\r\n", "\n")
    _, claimed = rr.plan_claims(revise_absorb._plan_fm(text))
    spine = _spine_rows(text) or []
    return frozenset(claimed) | frozenset(rr.spine_claimants(spine))


def _spine_writes(plan_text: str, item_id: str, all_rows: bool) -> list[str]:
    """`writes` of the live spine rows claiming `item_id` through `register_rows`; every live row's
    when `all_rows` (a criterion-credited item). A wont_do/backlogged/spun_off row is not live."""
    spine = _spine_rows(plan_text.replace("\r\n", "\n")) or []
    out: list[str] = []
    for srow in spine:
        if not isinstance(srow, Mapping) or srow.get("disposition") in rr._NON_CLAIMING_DISPOSITIONS:
            continue
        claimed = srow.get("register_rows")
        if not all_rows and not (isinstance(claimed, (list, tuple)) and item_id in map(str, claimed)):
            continue
        writes = srow.get("writes")
        if isinstance(writes, (list, tuple)):
            out.extend(str(w) for w in writes if isinstance(w, str) and w)
    return out


def _untrack_writes(plan_text: Optional[str], item_id: str) -> Optional[list[str]]:
    """The `writes` of every live untrack spine row mapped to `item_id` through `register_rows`; None
    when no such row exists (or the spine is unreadable)."""
    if not plan_text:
        return None
    from coordinator_core.ops.dispatch_emit import untrack_rows

    text = plan_text.replace("\r\n", "\n")
    ids = untrack_rows.untrack_row_ids(text)
    if not ids:
        return None
    out: list[str] = []
    mapped = False
    for srow in _spine_rows(text) or []:
        if not isinstance(srow, Mapping) or str(srow.get("id")) not in ids:
            continue
        if srow.get("disposition") in rr._NON_CLAIMING_DISPOSITIONS:
            continue
        claimed = srow.get("register_rows")
        if not (isinstance(claimed, (list, tuple)) and item_id in map(str, claimed)):
            continue
        mapped = True
        writes = srow.get("writes")
        if isinstance(writes, (list, tuple)):
            out.extend(str(w).replace("\\", "/") for w in writes if isinstance(w, str) and w)
    return out if mapped else None


def _untrack_hold(repo_root: Path, writes: Sequence[str]) -> tuple[str, Optional[str]]:
    """`("met", None)` when ls-files lists none of `writes` and each is on disk; `("owed", reason)` when
    the only gap is paths still in the index; `("fail", reason)` for a missing file, no paths or a git
    failure."""
    from coordinator_core.ops.dispatch_emit import untrack_rows

    why = untrack_rows.untrack_evidence_refusal(Path(repo_root), list(writes))
    if why is None:
        return "met", None
    if why.startswith("still in the index: ") and "not a file on disk" not in why:
        return "owed", why
    return "fail", why


class AfterPublishCommand(str):
    """An owed em-performed row's detail: `judge` lists the row it withholds open as
    `owed-after-publish <id>` where a plain operator command reads `awaiting_operator <id>`."""


def owed_rows(owed: Iterable) -> dict[str, str]:
    """`judge`'s `operator` map from a manifest's owed rows: an `operator` row maps to its command, an
    `em-performed` row (a post-publish verification) to an `AfterPublishCommand`. Other reasons
    (memo-send, live-measure) are left out: a live-measure row is closed by its stage's evidence."""
    out: dict[str, str] = {}
    for o in owed:
        if o.reason == "operator":
            out[o.id] = o.detail
        elif o.reason == "em-performed":
            out[o.id] = AfterPublishCommand(o.detail)
    return out


def _owed_by_open(row: Mapping, operator: Mapping[str, str]) -> bool:
    """True when `row` is owed only to EM/operator rows the manifest names (`owed_by` all in `operator`)."""
    owed = row.get("owed_by")
    return (
        isinstance(owed, list) and bool(owed) and all(isinstance(o, str) and o in operator for o in owed)
    )


_OWED_REMAINING_MARK = re.compile(
    r"\b(EM|em-performed|em-run|em_run|em-discharge|operator|owed|after publish|installed)\b", re.IGNORECASE
)


def _owed_named_in_remaining(row: Mapping, operator: Mapping[str, str]) -> list[str]:
    """The owed `operator` row ids a `not_met` row's `remaining` names, or [] unless every non-act entry names one."""
    remaining = row.get("remaining")
    if not isinstance(remaining, list) or not remaining:
        return []
    named: list[str] = []
    for entry in map(str, remaining):
        if entry in POST_COMMIT_ACTS:
            continue
        tokens = set(re.split(r"[^A-Za-z0-9_]+", entry))
        hit = [oid for oid in operator if oid in tokens and _OWED_REMAINING_MARK.search(entry)]
        if not hit:
            return []
        named.extend(h for h in hit if h not in named)
    return named


def mended_still_withholding(mended: Collection[str], verdict: object) -> set:
    """The ids in `mended` that some `not_met` item of `verdict` still names in `withheld_by`: a chunk
    is never mended for the ledger while a verdict row still rests on its withhold."""
    items = verdict.get("items") if isinstance(verdict, Mapping) else None
    if not isinstance(items, list):
        return set()
    return {
        i["withheld_by"] for i in items
        if isinstance(i, Mapping) and i.get("status") == "not_met"
        and isinstance(i.get("withheld_by"), str) and i["withheld_by"] in mended
    }


def _qualified_note_names(
    repo_root: Optional[Path], run_id: Optional[str], note_ids: Collection[str]
) -> dict[str, str]:
    """`{"<run> N<k>": canonical name}` for the run's live notes, own and carried: the bare `N<k>` when the
    run holds the note itself, else the qualified name unchanged. Carried notes need `repo_root`."""
    if not run_id:
        return {}
    names = {f"{run_id} {nid}": nid for nid in note_ids}
    if repo_root is None:
        return names
    try:
        own_dir = run_dir(repo_root, run_id)
        carried = carried_notes(repo_root, run_id)
    except LedgerRefused:
        return names
    own = {(e["note"], e["at"]): e["id"] for e in _note_entries(own_dir, run_id) if e["id"] in note_ids}
    for e in carried:
        bare = own.get((e["note"], e["at"]))
        if e["retracted"] is not None or (e["run"] == run_id and bare is None):
            continue
        for holder, nid in ((e["run"], e["id"]), (e.get("origin_run"), e.get("origin_id"))):
            if holder and nid and holder != run_id:
                names[f"{holder} {nid}"] = bare or f"{holder} {nid}"
    return names


def _resolve_note_names(rows: list, names: Mapping[str, str]) -> list:
    """`rows` with every `id` and `superseded_by` that names a live note rewritten to its canonical name."""

    def resolve(value: object) -> object:
        m = _NOTE_REF.match(value.strip()) if isinstance(value, str) else None
        return names.get(f"{m.group(1)} {m.group(2)}", value) if m else value

    return [
        {**row, **{k: resolve(row[k]) for k in ("id", "superseded_by") if k in row}}
        if isinstance(row, Mapping) else row
        for row in rows
    ]


def judge(
    ledger: Ledger, verdict: object, routed: Optional[Mapping[str, str]] = None,
    gated: Optional[Iterable[str]] = None, operator: Optional[Mapping[str, str]] = None,
    repo_root: Optional[Path] = None, plan_text: Optional[str] = None,
    wave_reviews: Sequence[Mapping] = (), noted_paths: Sequence[str] = (),
    code_paths: Sequence[str] = (), review_verdicts: Optional[int] = None,
    note_ids: Collection[str] = (), run_id: Optional[str] = None,
    measured_ids: Collection[str] = (), inline_review: Optional[Mapping] = None,
    reopen_closed_at: Optional[str] = None,
    verdict_basis: Optional[tuple[datetime, Mapping[str, str]]] = None,
    arrivals: Optional[Mapping[str, str]] = None,
) -> dict:
    """`{"pass": bool, "failures": [{"id", "reason"}], "open": [{"id", "reason"}]}` for a checker
    `verdict` (`{"items": [{"id", "status", "essential"?, "withheld_by"?, "superseded_by"?,
    "post_commit_acts"?, "remaining"?, "root_read"?}]}`, read through `normalize_verdict`) against
    the live register. `open` lists every `not_met` row let through (never passed as met).

    `operator` maps the manifest's `execution_mode: operator` plan-row ids to the command a person
    runs. A `not_met` row whose `withheld_by` is one of them classifies `awaiting_operator`: it
    passes, is listed open as `awaiting_operator <id>` with `row` and `command` keys.
    A verdict id naming an operator plan row is ignored, like a gated one. An `AfterPublishCommand`
    value (an owed em-performed row, see `owed_rows`) lists the row `owed-after-publish <id>` instead.

    `gated` is the stage manifest's gated chunk ids (`manifest.gated[].id`); None or empty withholds
    nothing. A verdict id naming a gated chunk is a plan row, not a requirement: it is ignored,
    not judged and never a failure. A `not_met` row whose `withheld_by` is in `gated` passes and is listed open
    (`withheld_by <id>`), whatever `all_of_pm_ask` or `essential` say; a `withheld_by` outside
    `gated` fails.

    `routed` maps an engine-routed item id to the engine root it was owed: a met/not_met/post_commit
    item whose `root_read` (string or list) does not name that root adds a failure; an entry may carry a
    trailing annotation, and a `not_met` row withheld by a gated chunk is exempt. It never
    removes one; None or empty is the cwd-only judgment.

    A row in `ledger.withheld` (ruled out of scope by a revise) is listed in `open` as
    `withheld by revision <id>` whether the verdict omits or judges it, and never fails.

    Every row needs exactly one judgment. `drifted` (lost or reinterpreted) always fails;
    `superseded` passes only when it names a later revision row; `not_met` fails when
    `all_of_pm_ask` is set or the row is essential (the default), else it passes listed open as
    `non-essential`; `post_commit` passes only when
    `post_commit_acts` is a non-empty list drawn from `POST_COMMIT_ACTS` (commit, sha_reply,
    sha_memo, baton_archive, plan_implemented, bug_close); `deferred` passes only with non-blank
    `deferred_by`, `deferral_reason` and `blocking_run_ids` (a list or one string), listed open as
    `deferred: True`; a design row never defers.

    A register row the verdict omits is judged as the `criterion` item when that item is `met` and
    `plan_text` maps the row (spine `register_rows` or `register_claims.rows`), and the row did not
    arrive after the verdict; every other omitted row fails `unjudged`. `verdict_basis`
    (`verdict_basis_of`) is the time of the verify read and `{id: text digest}` of the rows live then: a
    row outside it, one whose text differs (a dropped row's id given to a new row), or one that arrived strictly later (a revision row's `at`, else its `arrivals` time,
    `row_arrivals_of`, `{id: at}`), came after. With no readable basis every row came after, so the
    criterion credits none. `reopen_closed_at` is the `verify-reopen-closed` marker's UTC stamp
    (`reopen_closed_at_of`): an omitted row whose arrival (`at`, else its `arrivals` time) is
    strictly before it, or any omitted row when it is None, fails `JUDGEABLE_REASON` with `judgeable: True` (the run can still reopen verify for it);
    a row that arrived at or after it fails `UNJUDGED_REASON`, except that a mapped row under a met
    criterion with no basis is `JUDGEABLE_REASON` whatever that stamp holds.

    A design-conformance row (anchor `design-registry:<id>`) is always essential: `essential: false`
    is ignored, `post_commit` fails, and `met` passes only when `design_conformance.evidence_refusal`
    (given `repo_root` and the run's `plan_text`) returns None; a `met` that fails it is judged
    `not_met`, so an empty `met_by` never stands as met. `wave_reviews` (the review wave's
    `{agent_type, sidecar_path, verdict}` returns) and `noted_paths` (files the revise notes name)
    are default evidence beside the item's own `met_by`.

    `code_paths` (the run's declared code paths) with `review_verdicts` 0 or None (unsupplied counts
    as 0) sets `review_floor_note` on the result and fails nothing. A non-None
    `review_verdicts` adds `receipt` ("review: N verdicts") to the result.

    `note_ids` are the run's live revise-note ids (`note_ids(run_dir)`): a verdict item under one is
    not a register row and is not `NOT_A_ROW_REASON`; it passes only as `met`, else fails
    `NOTE_NOT_MET_REASON`; a live note id the verdict neither judges nor names as a `superseded_by`
    passes, listed in `open` as `LATE_NOTE_REASON` (a note is EM context; a late `verbatim` revision
    is a register row and fails `UNJUDGED_REASON` through the item loop); an `N<k>` id when the run
    stores no note is listed as `NOT_A_ROW_REASON`. A note never fails the verdict: an unmet note or an
    unstored `N<k>` id is an `advisory` entry flagged `NOTE_ADVISORY_KEY`, never a failure.
    A `superseded` item may name a live note id as its `superseded_by`. A note may also be named `<run> N<k>`
    (in `id` or `superseded_by`), this run's own or one carried from a linked run (`repo_root`).
    A `met` item's test freshness reads the run's own test-leg record (`run_id`, else `ledger.run_id`).
    Any other unregistered id is ignored and listed in the result's `advisory`
    (`[{id, reason}]`, present only when non-empty): it never fails the verdict."""
    floor = review_floor.floor_reason(list(code_paths), review_verdicts or 0)
    verdict = normalize_verdict(verdict)
    rows = verdict.get("items") if isinstance(verdict, Mapping) else None
    if not isinstance(rows, list):
        return {
            "pass": False, "failures": [{"id": None, "reason": "verdict carries no items list"}],
            "open": [],
        }
    note_names = _qualified_note_names(repo_root, run_id or ledger.run_id, note_ids)
    rows = _resolve_note_names(rows, note_names)
    carried_names = set(note_names.values()) - set(note_ids)
    gated_ids = set(gated or ())
    operator = dict(operator or {})
    by_id: dict[str, Mapping] = {}
    failures: list[dict] = []
    if not ledger.items and not ledger.withheld:
        failures.append({
            "id": None,
            "reason": empty_register_refusal(ledger.sizing_rel) if ledger.sizing_rel else EMPTY_REGISTER_REASON,
        })
    open_rows: list[dict] = []
    departures: list[dict] = []
    for row in rows:
        rid = row.get("id") if isinstance(row, Mapping) else None
        if not isinstance(rid, str):
            continue
        if rid in by_id:
            failures.append({"id": rid, "reason": "judged twice"})
        by_id[rid] = row
    order = {item.id: n for n, item in enumerate(ledger.items)}
    post_landing_ids = set(ledger.post_landing)
    criterion = by_id.get(CRITERION_ITEM_ID)
    if criterion is not None and criterion.get("status") != "met":
        criterion = None
    credited = _criterion_credited(plan_text) if criterion is not None else frozenset()
    for item in ledger.items:
        if item.id in ledger.unauthenticated_dispositions or (
            rr.pm_obligation(item.anchor) and by_id.get(item.id, {}).get("status") == "superseded"
        ):
            failures.append({"id": item.id, "reason": rr.PM_DISPOSITION_REASON})
            continue
        row = by_id.get(item.id)
        if item.text.lstrip().startswith(EM_CONTEXT_MARKER) and not _is_design(item.anchor):
            if row is None or row.get("status") != "met":
                open_rows.append({"id": item.id, "reason": "em-context"})
            continue
        if item.id in post_landing_ids:
            if _is_design(item.anchor):
                failures.append({"id": item.id, "reason": "a design row is met only on its evidence, never post_landing"})
                continue
            if row is None or row.get("status") in ("met", "post_commit"):
                open_rows.append({"id": item.id, "reason": OWED_POST_LANDING_REASON, "post_landing": True})
                continue
        if item.sandbox_discharge and not rr.pm_obligation(item.anchor):
            if row is None or row.get("status") != "met":
                entry = {
                    "id": item.id, "reason": f"{SANDBOX_DISCHARGE_REASON_PREFIX}{item.sandbox_discharge}",
                    "em_followup": item.sandbox_discharge,
                }
                if item.sandbox_discharge == "needs_pm":
                    entry["surface"] = "pm"
                open_rows.append(entry)
                continue
        if (
            row is None and criterion is not None and item.id in credited
            and not _arrived_after_verdict(item, verdict_basis, arrivals)
        ):
            row = {**criterion, "id": item.id}
        if row is None:
            arrived = item.at or (arrivals or {}).get(item.id, "")
            # No readable basis: the row is owed a judgment of its own, whenever the reopen closed.
            owed = verdict_basis is None and criterion is not None and item.id in credited
            if owed or reopen_closed_at is None or arrived < reopen_closed_at:
                failures.append({"id": item.id, "reason": JUDGEABLE_REASON, "judgeable": True})
            else:
                failures.append({"id": item.id, "reason": UNJUDGED_REASON})
            continue
        status = row.get("status")
        no_remaining = (
            not_met_without_remaining(row)
            and not row.get("withheld_by")
            and not has_explicit_owed_by(row)
        )
        if no_remaining and item.id not in post_landing_ids and _no_remaining_evidence(row):
            status = "met"
        design = _is_design(item.anchor)
        if design and status == "met":
            why = _design_failure(item, row, repo_root, plan_text, wave_reviews, noted_paths)
            if why is not None:
                failures.append({"id": item.id, "reason": why})
                status = "not_met"
        if status == "met" and not design:
            blocked = external_original.read_refusal(item.id, item.text, row)
            if blocked is not None:
                failures.append({
                    "id": item.id, "reason": blocked["reason"], "status": "BLOCKED",
                    "capture_age_s": blocked["capture_age_s"],
                })
                status = "not_met"
        if status == "met":
            refusal = _return_value_refusal(item, row)
            if refusal:
                failures.append({"id": item.id, "reason": refusal})
                continue
        if status == "met" and _hand_built(row):
            failures.append({"id": item.id, "reason": HAND_BUILT_REASON})
            status = "not_met"
        if status == "met":
            item_row = {rr.ROW_ID: item.id, rr.ROW_ANCHOR: item.anchor, rr.ROW_TEXT: item.text}
            if method_step.is_method_step(item_row):
                why = (
                    f"method-step row {item.id}: no repo root to check its trace against" if repo_root is None
                    else method_step.trace_refusal(item_row, plan_text or "", Path(repo_root))
                )
                if why is not None:
                    failures.append({"id": item.id, "reason": why})
                    status = "not_met"
        if status == "met" and not design and repo_root is not None and plan_text:
            untrack_writes = _untrack_writes(plan_text, item.id)
            if untrack_writes is not None:
                held, why = _untrack_hold(Path(repo_root), untrack_writes)
                if held == "owed":
                    row = {**row, "status": "post_commit", "post_commit_acts": [INDEX_UNTRACK_ACT]}
                    status = "post_commit"
                elif held == "fail":
                    failures.append({"id": item.id, "reason": f"untrack row {item.id}: {why}"})
                    continue
        gated_open = status == "not_met" and isinstance(row.get("withheld_by"), str) and row["withheld_by"] in gated_ids
        if routed and item.id in routed and status in ("met", "not_met", "post_commit") and not gated_open:
            reason = _misrouted(row, routed[item.id])
            if reason is not None:
                failures.append({"id": item.id, "reason": reason})
        if status not in STATUSES:
            failures.append({"id": item.id, "reason": f"status {status!r} is not one of {STATUSES}"})
        elif status == "drifted":
            failures.append({"id": item.id, "reason": "drifted: lost or reinterpreted in transit"})
        elif status == "departed":
            why = row.get(DEPARTURE_REASON_KEY)
            why = why.strip() if isinstance(why, str) else ""
            if design:
                failures.append({"id": item.id, "reason": "a design row is met only on its evidence, never departed"})
            elif not why:
                failures.append({"id": item.id, "reason": "departed without a recorded reason"})
            else:
                open_rows.append({"id": item.id, "reason": f"departed: {why}", "departed": True})
                departures.append({"id": item.id, "reason": why})
        elif status == "deferred":
            who, why, blocking = _deferral_fields(row)
            missing = [k for k, v in ((DEFERRER_KEY, who), (DEFERRAL_REASON_KEY, why), (BLOCKING_RUNS_KEY, blocking)) if not v]
            if design:
                failures.append({"id": item.id, "reason": "a design row is met only on its evidence, never deferred"})
            elif missing:
                failures.append({"id": item.id, "reason": f"deferred without {', '.join(missing)}"})
            else:
                open_rows.append({
                    "id": item.id, "reason": f"deferred by {who}: {why} (blocked by {','.join(blocking)})",
                    "deferred": True, DEFERRER_KEY: who, BLOCKING_RUNS_KEY: blocking,
                })
        elif status == "met":
            if not design and item.origin in PM_SOURCED_ORIGINS and item.id not in measured_ids and not _names_evidence(row):
                failures.append({
                    "id": item.id,
                    "reason": "met without evidence: name met_by or evidence, or judge it departed with a reason",
                })
            if repo_root is not None and plan_text:
                stale = stale_tests_refusal(
                    Path(repo_root),
                    _spine_writes(plan_text, item.id, all_rows=by_id.get(item.id) is None),
                    row,
                    run_id or ledger.run_id,
                    inline_review,
                )
                if stale is not None:
                    failures.append({"id": item.id, "reason": stale})
        elif status == "superseded":
            later = row.get("superseded_by")
            target = next((i for i in ledger.items if i.id == later), None)
            if (later in note_ids or later in carried_names) and later not in order:
                pass
            elif target is None or target.origin not in (ORIGIN_REVISION, ORIGIN_REQUIREMENT) or order[target.id] <= order[item.id]:
                failures.append({"id": item.id, "reason": f"superseded_by {later!r} names no later revision"})
        elif status == "post_commit":
            acts = row.get("post_commit_acts")
            if design:
                failures.append({"id": item.id, "reason": "a design row is met only on its evidence, never post_commit"})
            elif not isinstance(acts, list) or not acts:
                failures.append({"id": item.id, "reason": "post_commit names no post-commit act"})
            else:
                bad = next((a for a in acts if a not in POST_COMMIT_ACTS), None)
                if bad is not None:
                    failures.append({"id": item.id, "reason": f"post_commit act {bad!r} is not one of {POST_COMMIT_ACTS}"})
                elif INDEX_UNTRACK_ACT in acts and _untrack_writes(plan_text, item.id) is None:
                    failures.append({
                        "id": item.id,
                        "reason": f"post_commit act {INDEX_UNTRACK_ACT!r} names a row no untrack spine row maps",
                    })
        elif status == "not_met":
            withheld = row.get("withheld_by")
            if _owed_by_open(row, operator):
                owed = row["owed_by"]
                label = "owed-after-publish" if isinstance(operator[owed[0]], AfterPublishCommand) else "awaiting_operator"
                open_rows.append({
                    "id": item.id, "reason": f"{label} {', '.join(owed)}", "row": owed[0], "command": operator[owed[0]],
                })
            elif has_explicit_owed_by(row):
                failures.append({"id": item.id, "reason": f"not met: owed_by {row['owed_by']!r} names no authorised owner set"})
            elif isinstance(withheld, str) and withheld:
                if withheld in gated_ids:
                    open_rows.append({"id": item.id, "reason": f"withheld_by {withheld}"})
                elif withheld in operator:
                    label = "owed-after-publish" if isinstance(operator[withheld], AfterPublishCommand) else "awaiting_operator"
                    open_rows.append({
                        "id": item.id, "reason": f"{label} {withheld}",
                        "row": withheld, "command": operator[withheld],
                    })
                else:
                    failures.append({
                        "id": item.id,
                        "reason": f"withheld_by {withheld} names no gated chunk of the run's manifest",
                    })
            elif owed := _owed_named_in_remaining(row, operator):
                label = "owed-after-publish" if isinstance(operator[owed[0]], AfterPublishCommand) else "awaiting_operator"
                open_rows.append({
                    "id": item.id, "reason": f"{label} {', '.join(owed)}", "row": owed[0], "command": operator[owed[0]],
                })
            elif design or ledger.all_of_pm_ask or rr.pm_obligation(item.anchor) or row.get("essential", True) is not False:
                failures.append({
                    "id": item.id,
                    "reason": (
                        f"{NOT_MET_NO_REMAINING_REASON} and no evidence recorded" if no_remaining else "not met"
                    ) + (" (all_of_pm_ask: every row is mandatory)" if ledger.all_of_pm_ask and not design else ""),
                })
            else:
                open_rows.append({"id": item.id, "reason": "non-essential"})
    required = {
        item.id for item in ledger.items
        if rr.pm_obligation(item.anchor) or (ledger.all_of_pm_ask and item.origin != ORIGIN_PLAN_ROW and not _is_design(item.anchor))
    }
    obligated = {item.id for item in ledger.items if rr.pm_obligation(item.anchor)}
    failures.extend(
        {"id": row["id"], "reason": row["reason"]} for row in open_rows
        if row["id"] in required and row["reason"] != "em-context" and not row.get("departed") and not row.get("post_landing")
        and not row["reason"].startswith(SANDBOX_DISCHARGE_REASON_PREFIX)
        and not (row["id"] not in obligated and row["reason"].startswith("withheld_by "))
    )
    withheld_ids = {w["id"] for w in ledger.withheld}
    own_notes = set(note_ids) - set(order)
    unknown = sorted(set(by_id) - set(order) - withheld_ids - gated_ids - set(operator) - own_notes)
    note_advisory = [
        {"id": rid, "reason": f"{NOTE_NOT_MET_REASON}: advisory, never blocks", NOTE_ADVISORY_KEY: True}
        for rid in sorted(own_notes & set(by_id)) if by_id[rid].get("status") != "met"
    ]
    superseding = {
        r.get("superseded_by") for r in by_id.values() if r.get("status") == "superseded"
    }
    open_rows.extend(
        {"id": rid, "reason": LATE_NOTE_REASON, LATE_NOTE_KEY: True}
        for rid in sorted(own_notes - set(by_id) - superseding)
    )
    if not note_ids:
        fabricated = [rid for rid in unknown if re.fullmatch(r"N\d+", rid)]
        note_advisory.extend(
            {"id": rid, "reason": f"{NOT_A_ROW_REASON}: advisory, never blocks", NOTE_ADVISORY_KEY: True}
            for rid in fabricated
        )
        unknown = [rid for rid in unknown if rid not in fabricated]
    open_rows.extend(dict(w) for w in ledger.withheld)
    result = {"pass": not failures, "failures": failures, "open": open_rows}
    if departures:
        result["departures"] = departures
    advisory = note_advisory + [
        {"id": rid, "reason": f"{NOT_A_ROW_REASON}: ignored, never judged"} for rid in unknown
    ]
    if advisory:
        result["advisory"] = advisory
    if review_verdicts is not None:
        result["receipt"] = review_floor.receipt(review_verdicts)
    if floor is not None:
        result["review_floor_note"] = floor
    return result


def advisory_text(result: Mapping) -> Optional[str]:
    """One line naming each verdict id `judge` ignored (`result["advisory"]`), or None when it ignored none."""
    rows = result.get("advisory") or ()
    ids = [str(a["id"]) for a in rows if not a.get(NOTE_ADVISORY_KEY)]
    notes = [str(a["id"]) for a in rows if a.get(NOTE_ADVISORY_KEY)]
    parts = []
    if ids:
        parts.append(f"verdict ids that are not register rows were ignored: {', '.join(ids)}")
    if notes:
        parts.append(f"revise notes not judged met (advisory only): {', '.join(notes)}")
    return "; ".join(parts) or None


#: Aggregate process-time budget (seconds) for every wired re-run of one landing.
WIRED_RERUN_BUDGET_S = 0.3


#: Item key carrying the row's register `source_text` into `_rerun_wired_commands`.
_REQUIREMENT_TEXT_KEY = "requirement_text"


def _rerun_key(command: str, requirement_text: Optional[str]) -> str:
    """The `_rerun_wired_commands` result key: the command, plus the row's requirement text for a doc readback,
    so one grep cited by two rows cannot credit the row whose text it lacks."""
    from coordinator_core.ops.dispatch_emit import wired_check

    if requirement_text is None or not wired_check.is_doc_readback(command):
        return command
    return f"{command}\0{requirement_text}"


def _register_texts(repo_root: Path, sizing_rel: str) -> dict[str, str]:
    """`{row id: source_text}` of the sizing's register; `{}` when it cannot be read (the writer then refuses on its own)."""
    try:
        register = rr.read_register(_sizing_path(repo_root, sizing_rel).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(r.get(rr.ROW_ID)): str(r.get(rr.ROW_TEXT) or "") for r in register.rows} if register else {}


def _rerun_wired_commands(repo_root: Path, items: Iterable[Mapping]) -> dict[str, dict]:
    """`{_rerun_key(command, requirement_text): rerun_wired_check result}` for each distinct command a `wired: true`
    item cites; an item's `requirement_text` scopes a doc readback to its row.
    The runs share `WIRED_RERUN_BUDGET_S`: each gets the time remaining, and once it is spent every
    further command is demoted unspawned. Runs before the register lock is taken."""
    from coordinator_core.ops.dispatch_emit import wired_check

    results: dict[str, dict] = {}
    deadline = time.perf_counter() + WIRED_RERUN_BUDGET_S
    for item in items:
        evidence = rr.wired_evidence(item) if item.get("wired") is True else None
        if evidence is None:
            continue
        text = item.get(_REQUIREMENT_TEXT_KEY)
        text = text if isinstance(text, str) else None
        key = _rerun_key(evidence["command"], text)
        if key in results:
            continue
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            results[key] = {"passed": False, "reason": wired_check.NOT_RERUNNABLE, "output": ""}
        else:
            scoped = {} if key == evidence["command"] else {"requirement_text": text}
            results[key] = wired_check.rerun_wired_check(repo_root, evidence["command"], remaining, **scoped)
    return results


def apply_verdict(
    repo_root: Path, sizing_rel: str, verdict: Mapping, *, run_id: str, sha: str,
    wired_demoted: Optional[list] = None,
) -> list[dict]:
    """Write a passed verdict onto the register once the commit `sha` landed. A `wired: true` item
    stands only when its `command` re-ran at `repo_root` and exited 0 (`wired_check`); otherwise it
    lands unwired and `wired_demoted`, when given, receives `{id, command, reason}` per such row.
    Met and wired ->
    `met` with `<run_id>@<sha>` in met_by; met alone, or met whose `evidence_entry_point` is
    `hand-built-fixture` (no met_by entry) -> `partial`; superseded -> `waived` with the
    PM's superseding words as the ruling. A `post_commit` item whose acts are within
    `{commit, sha_reply, baton_archive, plan_implemented, bug_close}` is written as `met` (the landed commit
    is the act, and the landing performs the lifecycle acts); one naming
    `sha_memo` is `partial`, the engine sending no memo. A `deferred` item with all three deferral fields
    is `deferred` with a `ledger.deferred:<deferrer>:<run ids>` ruling (reason as quote); the next run lists
    the row open. A `not_met` item whose `remaining` is only
    post-commit acts reads as `post_commit` (`normalize_verdict`). Every judged row gets
    `last_progress_at`. A `post_landing` row, named or not, is never written `met`: it reads `partial`
    with `owed: {sha, run_id, at}` (unchanged when it already owes this `sha`)."""
    verdict = normalize_verdict(verdict)
    judged = {str(r.get("id")): r for r in verdict.get("items") or [] if isinstance(r, Mapping)}
    stamp = _now()
    texts = _register_texts(Path(repo_root), sizing_rel)
    reruns = _rerun_wired_commands(
        Path(repo_root),
        [{**r, _REQUIREMENT_TEXT_KEY: texts[rid]} if rid in texts else r for rid, r in judged.items()],
    )
    demoted: list[dict] = []

    def edit(rows: list[dict]) -> list[dict]:
        demoted.clear()
        text_of = {str(r.get(rr.ROW_ID)): str(r.get(rr.ROW_TEXT) or "") for r in rows}
        for row in rows:
            got = judged.get(str(row.get(rr.ROW_ID)))
            if (
                rr.is_post_landing(row)
                and row.get(rr.ROW_STATUS) not in (rr.STATUS_DEFERRED, rr.STATUS_WAIVED, rr.STATUS_MET)
                and (got is None or got.get("status") not in ("superseded", "deferred"))
            ):
                held = row.get(rr.ROW_OWED)
                if isinstance(held, Mapping) and held.get("sha") == sha:
                    continue
                row[rr.ROW_STATUS] = rr.STATUS_PARTIAL
                row[rr.ROW_OWED] = {"sha": sha, "run_id": run_id, "at": stamp}
                row[rr.ROW_LAST_PROGRESS_AT] = stamp
                continue
            if got is None or row.get(rr.ROW_STATUS) in (rr.STATUS_DEFERRED, rr.STATUS_WAIVED):
                continue
            status = got.get("status")
            evidence = rr.wired_evidence(got)
            wired = got.get("wired") is True and evidence is not None
            rerun = reruns[_rerun_key(evidence["command"], texts.get(str(row.get(rr.ROW_ID))))] if wired and evidence else {}
            if wired and status in ("met", "post_commit") and not rerun["passed"]:
                wired = False
                demoted.append({
                    "id": str(row.get(rr.ROW_ID)), "command": evidence["command"],
                    "reason": rerun["reason"],
                })
            memo_owed = status == "post_commit" and "sha_memo" in (got.get("post_commit_acts") or [])
            if status == "post_commit" and not memo_owed:
                status = "met"
            if status == "met" or memo_owed:
                row[rr.ROW_WIRED] = wired
                if wired:
                    row[rr.ROW_WIRED_EVIDENCE] = evidence
                else:
                    row.pop(rr.ROW_WIRED_EVIDENCE, None)
                if wired and not memo_owed and not _hand_built(got):
                    row[rr.ROW_STATUS] = rr.STATUS_MET
                    ref = f"{run_id}@{sha}"
                    met_by = [m for m in row.get(rr.ROW_MET_BY) or [] if isinstance(m, str)]
                    row[rr.ROW_MET_BY] = met_by + ([ref] if ref not in met_by else [])
                else:
                    row[rr.ROW_STATUS] = rr.STATUS_PARTIAL
            elif status == "superseded" and text_of.get(str(got.get("superseded_by"))):
                if rr.pm_obligation(row.get(rr.ROW_ANCHOR)):
                    continue
                row[rr.ROW_STATUS] = rr.STATUS_WAIVED
                row[rr.ROW_RULING] = {
                    rr.RULING_SOURCE: "pm", rr.RULING_QUOTE: text_of[str(got["superseded_by"])],
                    rr.RULING_REF: str(got["superseded_by"]), rr.RULING_ON: stamp[:10],
                }
            elif status == "deferred" and all(_deferral_fields(got)):
                who, why, blocking = _deferral_fields(got)
                row[rr.ROW_STATUS] = rr.STATUS_DEFERRED
                row[rr.ROW_RULING] = _deferral_ruling(who, why, blocking, stamp[:10])
            else:
                continue
            row[rr.ROW_LAST_PROGRESS_AT] = stamp
        return rows

    rows = _mutate_register(Path(repo_root), sizing_rel, edit)
    if wired_demoted is not None:
        wired_demoted.extend(demoted)
    return rows


def close_dischargeable(item: Mapping) -> bool:
    """True when `item`, after `normalize_verdict`'s per-item rule, is `post_commit` with a
    non-empty act list drawn only from `CLOSE_DISCHARGED_ACTS`."""
    if not isinstance(item, Mapping):
        return False
    got = normalize_verdict({"items": [item]})["items"][0]
    acts = got.get("post_commit_acts")
    return (
        got.get("status") == "post_commit" and isinstance(acts, list) and bool(acts)
        and all(isinstance(a, str) and a in CLOSE_DISCHARGED_ACTS for a in acts)
    )


def post_landing_owed(ledger: Ledger, sha: str, verdict: object = None) -> list[dict]:
    """`{id, sha}` per undischarged `post_landing` item of `ledger`: what the run still owes once `sha` landed.
    An item `verdict` rules `superseded` or `deferred` is not owed."""
    items = verdict.get("items") if isinstance(verdict, Mapping) else None
    ruled = {
        str(r.get("id")) for r in items or []
        if isinstance(r, Mapping) and r.get("status") in ("superseded", "deferred")
    }
    return [{"id": rid, "sha": sha} for rid in getattr(ledger, "post_landing", ()) if rid not in ruled]


def post_commit_owed(verdict: Mapping, sha: str, discharged: Collection[str] = ()) -> list[dict]:
    """What the run still owes once `sha` exists: `{id, acts, sha}` per `post_commit` item that
    names `sha_memo`, which the engine never sends, and `{id, acts, sha}` (the undischarged
    lifecycle acts) per `post_commit` item naming a `LIFECYCLE_ACTS` member absent from `discharged`;
    an item naming `PUBLISHED_CHECK_ACT` owes `{id, acts: [published_check], sha}`."""
    verdict = normalize_verdict(verdict)
    owed = []
    for r in verdict.get("items") or []:
        if not isinstance(r, Mapping) or r.get("status") != "post_commit":
            continue
        acts = [a for a in r.get("post_commit_acts") or [] if isinstance(a, str)]
        if "sha_memo" in acts:
            owed.append({"id": str(r.get("id")), "acts": acts, "sha": sha})
            continue
        undone = [a for a in acts if (a in LIFECYCLE_ACTS or a == INDEX_UNTRACK_ACT) and a not in discharged]
        if PUBLISHED_CHECK_ACT in acts:
            undone.append(PUBLISHED_CHECK_ACT)
        if undone:
            owed.append({"id": str(r.get("id")), "acts": undone, "sha": sha})
    return owed


#: Raw-text routes: `<file param>` names a UTF-8 file whose text becomes the inline `<field>`. Kept out
#: of `_PARAMS`, like the `notes` alias, because the `--help` epilog lists every `_PARAMS` field.
_FILE_ROUTES = (("note_file", "note"), ("verbatim_file", "verbatim"))


def _pipeline_script_sizing(script: Path) -> Optional[str]:
    """The sizing path an emitted research pipeline script closes against (its `"sizing": <rel>` params), else None."""
    try:
        match = re.search(r'"sizing": ("(?:[^"\\]|\\.)*")', script.read_text(encoding="utf-8"))
        return json.loads(match.group(1)) if match else None
    except (OSError, ValueError):
        return None


def _live_pipeline_sizing(root: Path, run_id: str) -> Optional[str]:
    """The sizing an emitted, unfinished research pipeline run closes against, else None."""
    from coordinator_core.ops.dispatch_emit import pipeline_run

    script = pipeline_run.emitted_pipeline_run(root, run_id)
    if script is None or pipeline_run.pipeline_run_state(root, run_id) == "finished":
        return None
    return _pipeline_script_sizing(script)


def _pipeline_add_paths_fields(outcome: Mapping) -> tuple[tuple, tuple]:
    """`(applied, refused)` rows a research pipeline run's reply owes its `add_paths`: footprint_widened when
    the plan was widened, one refused entry for the plain paths the footprint already covered."""
    applied = ("footprint_widened",) if outcome.get("footprint_widened") else ()
    covered = outcome.get("add_paths_covered")
    refused = (
        ({"input": "add_paths", "paths": list(covered), "reason": _ADD_PATHS_COVERED_REASON},) if covered else ()
    )
    return applied, refused


_ADD_PATHS_COVERED_REASON = "already covered by the run's write footprint: nothing to widen"


def _with_note(text: str, block: str) -> str:
    """`text` with the one-entry `notes_block` `block` added to its notes section, made in `write_ask`'s place
    (before coverage, not-researched and context sections) when absent."""
    from coordinator_core.ops.dispatch_emit import research_requirement_map as rmap
    from coordinator_core.ops.dispatch_emit.research_emit import NOTES_HEADING

    lines = text.rstrip("\n").split("\n")
    trailers = (rmap.COVERAGE_HEADING, "## Not researched", "## Context files")
    start = lines.index(NOTES_HEADING) + 1 if NOTES_HEADING in lines else 0
    at = next((i for i in range(start, len(lines)) if lines[i] in trailers), len(lines))
    head, tail = "\n".join(lines[:at]).rstrip("\n"), "\n".join(lines[at:])
    added = block.split("\n\n", 1)[1] if start else block
    return f"{head}\n\n{added.rstrip()}\n" + (f"\n{tail}\n" if tail else "")


def _record_revision_gap(
    root: Path, run_id: str, body: str, revision_kind: Optional[str] = None
) -> Optional[list[str]]:
    """Add the revision just appended to `run_id`'s revisions file to the `## Requirement coverage` section of the
    brief its members read, as a row with `gap: no question`; return the ids of every row of that section still
    carrying that gap, the new one included. None when the run's scratch dir holds no `ask.md` or `brief.md`.

    The row id is `<run_id>:revision-<n>`, n the revision's place in the revisions file. A revision answers no
    emitted question until the run is re-fired with one, so its row is always unassigned. On a notes-section run a
    non-question revision is added to the notes section instead, and is no gap."""
    from coordinator_core.ops.dispatch_emit import pipeline_run
    from coordinator_core.ops import research_rerun_emit_op as rerun
    from coordinator_core.ops.dispatch_emit import research_requirement_map as rmap
    from coordinator_core.ops.dispatch_emit.research_emit import ASK_FILE, BRIEF_FILE, notes_block

    scratch = (Path(root) / pipeline_run.revisions_rel(run_id)).parent
    brief = next((p for p in (scratch / ASK_FILE, scratch / BRIEF_FILE) if p.is_file()), None)
    if brief is None:
        return None
    try:
        count = len(
            pipeline_run.REVISION_HEADING_RE.findall(
                (Path(root) / pipeline_run.revisions_rel(run_id)).read_text(encoding="utf-8"),
            )
        )
        text = brief.read_text(encoding="utf-8")
    except OSError:
        return None
    rid = f"{run_id}:revision-{count}"
    row = {"id": rid, "origin": rmap.ORIGIN_REVISE, "revision_id": rid, "text": body}
    block = rmap.coverage_block([row], {rid: {"question": None, "owner": None}})
    kind = revision_kind or rmap.DEFAULT_REVISION_KIND
    apart = kind != "question" and rerun._recorded_run(Path(root), run_id).record.get("format") == rerun.FORMAT_NOTES
    changed = False
    if apart:
        if f"### {rid} (" not in text:
            text = _with_note(text, notes_block([{"id": rid, "kind": kind, "text": body.strip()}]))
            changed = True
    elif f"- {rid} | " not in text:
        lines = text.rstrip("\n").split("\n")
        at = next((i for i, ln in enumerate(lines) if ln.strip() == rmap.COVERAGE_HEADING), None)
        if at is None:
            lines += ["", *block.rstrip("\n").split("\n")]
        else:
            end = next((i for i in range(at + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
            while end > at + 1 and not lines[end - 1].strip():
                end -= 1
            lines[end:end] = [block.splitlines()[2]]
        text = "\n".join(lines) + "\n"
        changed = True
    if changed:
        try:
            brief.write_text(text, encoding="utf-8", newline="\n")
        except OSError:
            return None
        declare_write(brief)
    section: list[str] = []
    inside = False
    for ln in text.splitlines():
        if ln.startswith("## "):
            inside = ln.strip() == rmap.COVERAGE_HEADING
        elif inside:
            section.append(ln)
    return [
        ln[2:].split(" | ", 1)[0] for ln in section if ln.startswith("- ") and ln.rstrip().endswith(rmap.NO_QUESTION_GAP)
    ]


def _run_of_sizing(params: dict, root: Path) -> tuple[dict, Optional[dict]]:
    """Replace `sizing` in `params` by the `run_id` of that sizing's newest research pipeline run, else of its halted run;
    kept out of `_PARAMS` like the `notes` alias."""
    from coordinator_core.ops.dispatch_emit import halted_run, pipeline_run
    from coordinator_core.ops.dispatch_emit.run_token import normalize_sizing_rel

    if "run_id" in params:
        return params, {"error": "workflow.revise takes `run_id` or `sizing`, send one of them"}
    sizing = params["sizing"]
    if not isinstance(sizing, str) or not sizing:
        return params, {"error": "workflow.revise params.sizing must be a non-empty string"}
    newest = pipeline_run.newest_run_for_sizing(root, normalize_sizing_rel(root, sizing))
    if newest is not None:
        return {**{k: v for k, v in params.items() if k != "sizing"}, "run_id": newest}, None
    try:
        found = halted_run.halted_run_to_resume(root, sizing)
    except halted_run.AmbiguousHaltedRuns as exc:
        return params, {"error": str(exc)}
    if not found:
        return params, {"error": f"workflow.revise: no halted run for sizing {sizing}"}
    return {**{k: v for k, v in params.items() if k != "sizing"}, "run_id": found}, None


def _read_verbatim_files(params: dict, repo_root: Path) -> tuple[dict, Optional[dict]]:
    """Replace `note_file` / `verbatim_file` in `params` by the file's text as `note` / `verbatim`.

    The text is decoded from bytes and never passed through json or newline translation, so a
    Windows path's `\\r` / `\\n` sequences and any CR in the file reach the store exactly as written.
    Returns `(params, None)` or `(params, {"error": ...})`.
    """
    if not isinstance(params, dict) or not any(key in params for key, _ in _FILE_ROUTES):
        return params, None
    out = dict(params)
    for key, field in _FILE_ROUTES:
        if key not in out:
            continue
        named = out.pop(key)
        if not isinstance(named, str) or not named.strip():
            return params, {"error": f"workflow.revise params.{key} must be a non-empty path string"}
        inline = [f for f in ((field, "notes") if field == "note" else (field,)) if out.get(f) is not None]
        if inline:
            return params, {"error": f"workflow.revise takes `{key}` or `{inline[0]}`, not both"}
        path = Path(named)
        if not path.is_absolute():
            path = main_worktree_root(repo_root) / path
        try:
            raw = path.read_bytes()
            text = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            return params, {"error": f"workflow.revise params.{key}: cannot read {named!r} as UTF-8 text: {exc}"}
        if len(raw) > VERBATIM_BYTE_CAP + 2:
            return params, {"error": f"workflow.revise params.{key}: {named!r} exceeds {VERBATIM_BYTE_CAP} bytes"}
        for tail in ("\r\n", "\n"):
            if text.endswith(tail):
                text = text[: -len(tail)]
                break
        out[field] = text
    return out, None


def _planning_or_fired(root: Path, name: str, rd: Path) -> bool:
    """True for a markerless `minted`-stage run that is still planning (`plan_started_at`) or has a live headless fire."""
    from coordinator_core.ops.dispatch_emit import halted_run

    try:
        stage = json.loads((rd / "run-stage.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        stage = None
    if isinstance(stage, dict) and stage.get("plan_started_at"):
        return True
    return halted_run.fire_live(root, name)


def _live_successor(root: Path, name: str) -> bool:
    """True when run `name` can still read a revision: a `halted` or `resumed` marker, or a started run with no marker."""
    from coordinator_core.ops.dispatch_emit import halted_run

    rd = root / RECORD_DIR_ROOT / name
    marker = halted_run._read(rd)
    if marker is None:
        if read_run(rd) is None:
            return False
        return not halted_run._is_shell(rd) or _planning_or_fired(root, name, rd)
    return marker.get("status") in (halted_run.STATUS_HALTED, halted_run.STATUS_RESUMED)


def _superseded_successor(
    root: Path, run_id: str, _seen: frozenset = frozenset(),
) -> tuple[Optional[str], Optional[str]]:
    """`(successor, None)` for a superseded run with exactly one active successor, `(None, refusal)` when none or
    several qualify, `(None, None)` for a run that is not superseded."""
    from coordinator_core.ops.dispatch_emit import halted_run

    if not safe_id(run_id) or run_id in _seen:
        return None, None
    marker = halted_run._read(root / RECORD_DIR_ROOT / run_id)
    if not marker or marker.get("status") != halted_run.STATUS_SUPERSEDED:
        return None, None
    named: set[str] = set()
    evidence = marker.get(halted_run.SUPERSEDED_EVIDENCE_FIELD)
    for cand in (evidence.get("successor") if isinstance(evidence, dict) else None, marker.get("superseded_by")):
        if isinstance(cand, str) and safe_id(cand) and cand != run_id:
            named.add(cand)
    sizing_rel = marker.get("sizing_rel")
    if isinstance(sizing_rel, str) and sizing_rel:
        for name in halted_run.bound_runs(root, sizing_rel):
            if name != run_id and safe_id(name) and halted_run._resumes(root / RECORD_DIR_ROOT, name, run_id):
                named.add(name)
    live: set[str] = set()
    for name in sorted(named):
        if _live_successor(root, name):
            live.add(name)
            continue
        further, _ = _superseded_successor(root, name, _seen | {run_id})
        if further:
            live.add(further)
    if len(live) == 1:
        return next(iter(live)), None
    if live:
        return None, (
            f"workflow.revise: run {run_id} is superseded and has more than one active successor "
            f"({', '.join(sorted(live))}); name the one to revise by `run_id`"
        )
    return None, (
        f"workflow.revise: run {run_id} is superseded and has no active successor that would read the revision"
        + (f" (checked {', '.join(sorted(named))})" if named else "")
        + "; refire its sizing or name a live run by `run_id`"
    )


def _protest_reply(params: dict) -> dict:
    """The one halt open to an agent that judges a standing PM verbatim unworkable: `protest_pm_verbatim`
    `{row_id, reasons: [...]}` replies the `pm_verbatim_protest` halt for the PM and changes no row."""
    from coordinator_core.rulings.citations import build_pm_verbatim_protest

    protest = params["protest_pm_verbatim"]
    reasons = protest.get("reasons")
    row_id = str(protest.get("row_id") or "").strip()
    if not row_id or not isinstance(reasons, list) or not any(isinstance(r, str) and r.strip() for r in reasons):
        return {"error": "workflow.revise protest_pm_verbatim: pass {row_id, reasons: [explicit reason, ...]}"}
    return {
        **build_pm_verbatim_protest(
            verbatim_id=row_id, verbatim_text=str(protest.get("verbatim_text") or f"register row {row_id}"),
            reasons=[r for r in reasons if isinstance(r, str)], stage="revise",
        ),
        "run_id": params["run_id"],
    }


def _recorded_pm_turn_holds(root: Path, session: str, text: str) -> bool:
    """True when a PM turn recorded for `session` contains `text`: a cited turn alone never makes a standing verbatim."""
    from coordinator_core.ops.baton_pm_turns import read_turns

    try:
        found = read_turns(session_id=session or None, cwd=str(root), all_turns=True)["turns"]
    except Exception:  # noqa: BLE001 -- no readable turn log proves nothing, so nothing is recorded
        return False
    wanted = _norm(text)
    return any(wanted in _norm(t.get("prompt") or "") for t in found)


def _record_pm_revision(root: Path, params: dict) -> None:
    """A `workflow.revise` `verbatim` the PM sent (`origin: pm`, cited by `turn`) joins the standing-verbatim
    feed, so later runs and stages are bound by it."""
    turn, text = params.get("turn"), params.get("verbatim")
    if params.get("origin") != PM_ORIGIN_PARAM or not isinstance(turn, dict) or not isinstance(text, str) or not text.strip():
        return
    try:
        from coordinator_core.rulings import store

        session, ts = str(turn.get("session") or "").strip(), str(turn.get("ts") or "").strip()
        if not _recorded_pm_turn_holds(root, session, text):
            return
        vid = re.sub(r"[^A-Za-z0-9._-]+", "-", f"{params['run_id']}.{session}.{ts}").strip("-.")
        store.upsert_verbatim(
            root, verbatim_id=vid, pm_turn=f"session:{session}#ts:{ts}", text=text, recorded=ts[:10] or _now()[:10],
        )
    except (ValueError, OSError):
        return


@register_op("workflow.revise")
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "workflow.revise": params `run_id` (str, required unless `sizing`; `sizing` (str, a sizing path)
    stands for it and names that sizing's halted run, sending both is refused, an unmatched or ambiguous
    sizing refuses by name), `verbatim` (str, a requirement), `requirement` (str, a binding requirement that is not the PM's words:
    needs `from`, mints an open register row anchored `requirement@<UTC> from <sender>`, or queues it for `bind`
    on a run with no emit yet; refused with `verbatim`, `origin` or `out_of_scope`), `note` (str, free
    text that adds no row; `notes` is its alias, a str or a list of str joined by newline, and
    sending both is refused), `revision_kind` (str, "question", "note", "constraint" or "direction": what a
    research pipeline run's revision is, stamped in its heading; goes with exactly one `note` or `verbatim`
    and no other act; refused on any other run; omitted, the revision is unmarked and reads as a note),
    `from` (str, the peer session sending the revision; stamped on the
    row), `all_of_pm_ask` (bool), `out_of_scope` (list of register row ids, needs
    `verbatim`: each is deferred with the verbatim as
    its ruling, carried open on the commit, and replied as `withheld`), `withhold_paths` (list of
    `{path, reason}`: product paths the run's terminal commit leaves out, recorded to the run's
    `withhold.jsonl`; needs an emitted run, no sizing, adds no row; replied as `withhold_paths`;
    an entry may carry `blocker_run`, a run id whose landing lifts that withhold), `release_withhold`
    (list of `{path, reason}`: lifts each exact path currently withheld on the run or its predecessors,
    appended to the run's `withhold.jsonl`; a path not currently withheld refuses with nothing written;
    replied as `release_withhold`), `accept_partial` (list of `{chunk, reason}`: PARTIAL chunks whose dependents the refire starts,
    recorded to the run's `accept_partial.jsonl`; needs an emitted run, no sizing, adds no row; replied
    as `accept_partial`), `park_rows` (list of `{row, reason}`: rows the next emit and a refire hold out of
    dispatch with their dependents, recorded to the run's `parked_rows.jsonl`; same preconditions; replied
    as `park_rows`),
    `credit_chunks` (list of `{chunk, evidence}`: stranded chunks the EM rules complete, recorded to
    the run's `credit.jsonl` for the re-fired terminal commit to re-grade; needs an emitted run, no
    sizing, adds no row; replied as `credit_chunks`), `order_rows` (list of chunk ids: the rows a refire
    schedules first, and stages when the row is unfinished with no recorded reason; each a row of the bound
    plan's spine, recorded to the run's `order.jsonl`; `[]`
    clears; needs an emitted run, adds no row; replied as `order_rows`; a `note` or `verbatim` naming an
    order with no `order_rows` replies `unapplied: [{kind: ordering, text, use: order_rows}]`), `retract_note` (`{note_id, reason}`: withdraws
    one of the run's notes as applied by hand, appended to the run's `notes.jsonl` and never deleted;
    needs an emitted run, no sizing, adds no row; replied as `retracted_note`), `retract_row`
    (`{row_id, reason}`: deletes one open, unclaimed revision row of the bound sizing's register;
    replied as `retracted_row`), `build_only` (bool: removes the bound sizing's
    `research` block; needs an emitted run bound to a sizing; adds no row; replied as `research_dropped`),
    `post_landing` (list of register row ids: stamps `proof_class: post_landing`, so each lands owed and is
    met only by `ledger.post_serve_verdict`; needs a run bound to a sizing; replied as `post_landing`),
    `stop_after` (str, only "plan": records the park marker so `dispatch.ask_stage` parks the run after
    planning; needs an emitted run; adds no row; replied as `stop_after`; a run that has staged is left
    untouched and a same-lineage successor that parks after plan is minted (once), replied as `successor`,
    `park_source` and `next`, the call that emits it),
    `base_ref` (str, a git ref without whitespace: the ref every premise check of the run's plan reads,
    recorded to the run's `base_ref.json` and found again on a refire through the sizing; needs an
    emitted run, adds no row; replied as `base_ref`),
    `test_targets` (list of repo-relative test paths, each validated to exist, an optional `::node` suffix
    kept: scoped tests the run's next verify runs, recorded witnessed to the run's `test_targets.jsonl` and
    merged into the stage's targets; adds no write and no row; needs an emitted run; replied as
    `test_targets: [{path, witness}]`),
    `owned_red` (list of `{nodeid, owner_run_id, reason?}`: failing tests another run owns, recorded to
    the run's `owned_red.jsonl`; needs an emitted run, adds no row; replied as `owned_red`),
    `pre_existing` (list of `{nodeid, reason}`: failing tests the EM rules pre-existing at the run base,
    recorded to the run's `pre_existing_ruled.jsonl` for `review.reverify`; needs an emitted run, adds no
    row; replied as `pre_existing`),
    `add_paths` (list of repo-relative path strings: write paths the run was not sized for, widening
    the plan by an engine-written W<n> row that dispatches a worker to make the edit; for an edit already
    made use add_writes; needs a run bound to a sizing with a readable plan; replied as
    `footprint_widened`),
    `add_writes` (list of `{chunk, path, reason}`: admits an edit ALREADY MADE into the run's declared
    writes with no new work; to dispatch new work use add_paths; the witnessed route for a file outside the run's writes:
    `chunk` is a row of the plan spine, `reason` non-empty; refused with nothing written when no EM session
    resolves as witness or another live run owns the path; the path widens the chunk's row like `add_paths`
    and is recorded in `add_writes.jsonl` for review prep; needs an emitted run; replied as
    `add_writes: [{chunk, path, reason, witness}]`),
    `widen_row` (list of `{chunk, path, reason}`: widens one existing OPEN or coded plan row's declared
    writes with a path not yet edited, so that row's resume worker is briefed to make the edit; same
    witness and live-owner refusals as add_writes, a closed row refuses; stamped onto the row's `writes`,
    recorded in `widen_row.jsonl` and never in `add_writes.jsonl`; needs an emitted run; replied as
    `widen_row: [{chunk, path, reason, witness}]`),
    `unwiden` (list of `{row, reason}`: withdraws engine-written `W<n>` footprint rows, each an open row whose
    body starts `Engine-written by workflow.revise on run ` and that no other row depends on, from the
    plan spine and tombstones them in the widen records of this run and its predecessors; any other row
    refuses with nothing written; combines with `note` only; needs an emitted run bound to a sizing with a
    readable plan; replied as `unwidened: [{row, paths, still_covered}]`),
    `move_widened` (`{path, from, to, reason}`: moves one widened path from one open plan row to another in one
    witnessed call; the plan row's `writes` and the run's `widened-paths.jsonl` both name the new row, sibling
    widened paths stay put; refuses, writing nothing, when the source never held the path, either row is closed,
    the path is the source's own planned write, a row is not on the spine, no EM session resolves as witness, or
    another live run owns the path; an emptied engine-written `W<n>` source leaves the plan; combines with `note`
    only; needs an emitted run bound to a sizing with a readable plan; briefs and commit sets change at the next
    stage or resume; replied as `move_widened: {path, from, to, reason, witness, retired_row}`),
    `origin` (str, only "pm", needs `verbatim` and `turn` `{session, ts}`: the verbatim is the PM's words
    re-carried by the EM; it mints a `pm_verbatims` row, never a `revision` row; refused without a turn),
    `claim` (bool, needs `verbatim` and a run bound to a sizing whose plan claims it: the minted row is
    claimed on the plan with its pin and added to `ruled` on the plan's ledger-halt pointer in the
    same call; replied as `claimed: [id]`),
    `bind_plan` (str, a repo-relative path to an approved plan under `docs/plans`, takes only `run_id`
    and `from`: records the plan's sizing on a minted-only run's token so its launch resumes that plan
    instead of re-entering sizing; refuses a run past minted, a plan not approved, one with no readable
    `sizing_object`, and a token already bound to another sizing),
    `note_file` / `verbatim_file` (str, a path, repo-relative or absolute, to a UTF-8 text file: its
    bytes, one trailing newline stripped, become `note` / `verbatim` and are never JSON-decoded;
    refused beside the inline field it stands for).
    Pass any `note` or `verbatim` holding a backslash (a Windows path: a `\\r` or `\\n` in it is a path
    separator, and inline JSON decodes it to CR or LF) through `note_file` / `verbatim_file`.

    Appends a stamped revision row to the run's requirements (its sizing's requirement_register),
    which every later stage of the run reads at its start. Replies `{ok, run_id, item, items,
    all_of_pm_ask, sizing, ledger, run_live}` plus `warning` and `pin_drift` (the drifted row ids)
    when the sizing's plan pinned rows the register no longer matches, and `warning` plus
    `unclaimed_rows` when its register_claims omit register rows, and `canvas_conflicts` (the flags
    `{rule, source_ref, source_excerpt, candidate_excerpt, reason}`, stamped on the note) plus `warning`
    when a `note` contradicts the PM's words or a governing canvas's SETTLED.md decision: the note is
    still stored, never refused; `item` is the new row id
    (`Q<n>` while a raw ask's sizing is not yet minted), `run_live` is false once the run's commit
    token is redeemed, or absent with no fresh stage record under a live owner, or the run holds a `halted` marker (nothing will read it: the
    marker is stamped `revised_at` and the reply names the fresh refire). On an emitted research pipeline
    run (`pipeline-` id) only `verbatim` and `note` are taken: they append to the run's revisions file and
    reply `{ok, run_id, delivered, revisions, run_live: None, item: None, note}`; a finished run, a
    pre-revision script, a note asking a stage to message a peer ("stages cannot message peers"), or any
    other parameter replies an error. A halted pipeline run keeps the revision in its revisions file for the
    refire and replies `delivered: false, run_live: false, pipeline_kept_for_refire: true` with `next.kind`
    `refire`; a finished one replies `delivered: false, run_live: false` and appends nothing. `sizing` resolves
    to the newest pipeline run of that sizing, else to its halted ask or warp run. A verbatim/note-only revise to the `ask-` id of a run whose
    research pipeline is live resolves to that `pipeline-` run: `run_id` is the executing id,
    `requested_run_id` the ask id, `run_live` true. A refused request replies `{"error": str}`.
    """
    if repo_root is None:
        return {"error": "workflow.revise requires repo_root"}
    params, refused = _read_verbatim_files(params, Path(repo_root))
    if refused is not None:
        return refused
    if "sizing" in params:
        params, refused = _run_of_sizing(params, main_worktree_root(Path(repo_root)))
        if refused is not None:
            return refused
    if "notes" in params:
        if "note" in params:
            return {"error": "workflow.revise takes `note`; `notes` is its alias, send one of them"}
        notes = params["notes"]
        params = {k: v for k, v in params.items() if k != "notes"}
        if isinstance(notes, (list, tuple)) and all(isinstance(n, str) for n in notes):
            notes = "\n".join(notes)
        params["note"] = notes
    refusal = validate_params("workflow.revise", params, _PARAMS, strict=True)
    if refusal is not None:
        return refusal
    for field in ("note", "verbatim", "requirement"):
        text = params.get(field)
        reason = fallback_refusal(text) if isinstance(text, str) else None
        if reason is not None:
            return {"error": f"workflow.revise {field}: {reason}"}
    if params.get("protest_pm_verbatim") is not None:
        return _protest_reply(params)
    root = main_worktree_root(Path(repo_root))
    if params.get("bind_plan") is not None:
        return _bind_plan(root, params)
    successor, superseded_refusal = _superseded_successor(root, params["run_id"])
    if superseded_refusal is not None:
        return {"error": superseded_refusal}
    if successor is not None:
        reply = _handler({**params, "run_id": successor}, repo_root=repo_root)
        if "error" in reply:
            return reply
        return {
            **reply, "requested_run_id": params["run_id"], "superseded_run_id": params["run_id"],
            "successor": successor, "resolved_to_successor": successor,
        }
    outcome: dict = {}
    try:
        ledger, dir_, added = revise(
            root, params["run_id"], build_only=bool(params.get("build_only")), outcome=outcome, verbatim=params.get("verbatim"), requirement=params.get("requirement"), all_of_pm_ask=params.get("all_of_pm_ask"),
            out_of_scope=params.get("out_of_scope") or (), note=params.get("note"),
            sender=params.get("from"), withhold_paths=params.get("withhold_paths") or (),
            release_withhold=params.get("release_withhold") or (),
            credit_chunks=params.get("credit_chunks") or (), stop_after=params.get("stop_after"),
            base_ref=params.get("base_ref"), retract_note=params.get("retract_note"), claim=bool(params.get(CLAIM_PARAM)),
            owned_red=params.get("owned_red") or (), pre_existing=params.get("pre_existing") or (), add_paths=params.get("add_paths") or (),
            retract_row=params.get("retract_row"), widened=params.get("widened") or (),
            accept_partial=params.get("accept_partial") or (), park_rows=params.get("park_rows") or (),
            ledger_verdict=params.get("ledger_verdict"),
            order_rows=params.get("order_rows"), origin=params.get("origin"), turn=params.get("turn"),
            unwiden=params.get("unwiden") or (), exit_criterion=params.get("exit_criterion"),
            add_writes=params.get("add_writes") or (), widen_row=params.get("widen_row") or (),
            move_widened=params.get("move_widened"), test_targets=params.get("test_targets") or (),
            revision_kind=params.get("revision_kind"), post_landing=params.get("post_landing") or (),
        )
    except LedgerRefused as exc:
        return {"error": str(exc), **({"code": exc.code} if exc.code else {})}
    _record_pm_revision(root, params)
    if outcome.get("parked_successor"):
        return _parked_successor_reply(root, params, outcome["parked_successor"], ledger, dir_, added)
    if outcome.get("pipeline_finished") or outcome.get("pipeline_kept_for_refire"):
        kept = bool(outcome.get("pipeline_kept_for_refire"))
        refire = (
            _refire(
                outcome["pipeline_sizing"], root, halted=True,
                named=_named_refire_call(
                    dir_, params["run_id"], params.get("stop_after"), root, outcome["pipeline_sizing"],
                ),
            )
            if kept and outcome.get("pipeline_sizing") else {}
        )
        add_applied, add_refused = _pipeline_add_paths_fields(outcome)
        appended = (
            (f"revision appended to {outcome['pipeline_revisions']}",) if outcome.get("pipeline_revision_appended") else ()
        )
        return _mutation_reply(
            (appended + add_applied) if kept else ("run finished: nothing recorded",), add_refused if kept else (),
            params["run_id"],
            run_id=params["run_id"], delivered=False, run_live=False, item=None,
            **({"revisions": outcome["pipeline_revisions"], "pipeline_kept_for_refire": True} if kept else {}),
            **({"next": refire["next"]} if "next" in refire else {}),
            **({"footprint_widened": outcome["footprint_widened"]} if kept and add_applied else {}),
            **({"unassigned_requirements": outcome["unassigned_requirements"]} if kept and "unassigned_requirements" in outcome else {}),
            **_unapplied_fields(params),
            note=(
                "run halted: the note is kept in the run's revisions file and no stage reads it until the refire "
                "carries it into the fresh run" + (" (next.call)." if "next" in refire else ".")
                if kept else
                "run finished: revision not delivered; nothing reads it until a refire."
            ),
        )
    if "pipeline_revisions" in outcome:
        executing = outcome.get("executing_run")
        add_applied, add_refused = _pipeline_add_paths_fields(outcome)
        appended = (
            (f"revision appended to {outcome['pipeline_revisions']}",) if outcome.get("pipeline_revision_appended") else ()
        )
        return _mutation_reply(
            appended + add_applied, add_refused, params["run_id"],
            run_id=executing or params["run_id"], delivered=True, revisions=outcome["pipeline_revisions"],
            run_live=True if executing else None, item=None,
            mailed_stages=outcome.get("mailed_stages", []), **_unapplied_fields(params),
            **({"unassigned_requirements": outcome["unassigned_requirements"]} if "unassigned_requirements" in outcome else {}),
            **({"footprint_widened": outcome["footprint_widened"]} if add_applied else {}),
            **({"requested_run_id": params["run_id"]} if executing else {}),
            **({"warning": "revision not mailed to: " + ", ".join(outcome["unreached_stages"])}
               if outcome.get("unreached_stages") else {}),
            note="appended to the run's revisions file: if the run is still running, each stage reads it "
                 "at its next stage start; a stage already running does not see it.",
        )
    if read_run(dir_) is None:
        held_refused = (
            ({"input": "widened", "reason": "run not emitted yet: no run directory to record the widen in"},)
            if params.get("widened") else ()
        )
        return _mutation_reply(
            ((f"row {added} held for emit",) if added else ())
            + (("note queued for the run's start",) if outcome.get("note_queued") else ()),
            held_refused, params["run_id"],
            run_id=params["run_id"], item=added, items=len(ledger.items),
            all_of_pm_ask=False, sizing=None, ledger=None, run_live=False, held=True,
            **_conflict_fields(outcome.get("canvas_conflicts")), **_unapplied_fields(params),
            note=(
                "run not emitted yet: the note is queued for the run's start and is read at its first emit."
                if outcome.get("note_queued") and not added
                else "run not emitted yet: the revision is held and folds into the ledger at emit."
                + (" The note is queued for the run's start." if outcome.get("note_queued") else "")
            ),
        )
    from coordinator_core.ops.dispatch_emit import halted_run, run_token

    widen_refused: list[dict] = []
    landed_sha, verdict_refused = None, None
    if isinstance(params.get("ledger_verdict"), dict):
        landed_sha, verdict_refused = _land_on_verdict(root, params["run_id"], dir_, ledger, params["ledger_verdict"])
        if verdict_refused:
            widen_refused.append({"input": "ledger_verdict", "reason": verdict_refused})
    reopened = False
    if params.get("reopen"):
        from coordinator_core.ops.dispatch_emit import run_cancel

        reopened = run_cancel.reopen(root, params["run_id"], params["reopen"])
        if not reopened:
            widen_refused.append({"input": "reopen", "reason": "the run is not cancelled; nothing to reopen"})
    halted_run.reconcile_phantom_resumed(dir_, root)  # a phantom `resumed` marker is halted again, so the re-emit below finds a sizing
    halted_run.supersede_emit_halt_by_live_stage(root, params["run_id"])  # a stale emit-failure halt over a run its stage shows executing
    halted_run.mark_revised(dir_, _now())
    resumed_live = _resumer_driving(root, params["run_id"], dir_, halted_run)
    # a `halted` marker outranks a live pid: only a fire started after a resume supersedes it (above)
    marked_halted = (halted_run._read(dir_) or {}).get("status") == halted_run.STATUS_HALTED
    driver_live = not marked_halted and _fire_driver_proven_live(root, params["run_id"])
    halted = halted_run.revised_halt(dir_) is not None and not resumed_live and not driver_live
    live = resumed_live or driver_live or _run_driven(root, params["run_id"], ledger.sizing_rel, halted, run_token)
    unproven = (
        not live and not halted and _own_token_unproven(root, params["run_id"], run_token)
    )
    out = {
        "ok": True,
        "run_id": params["run_id"],
        "item": added,
        "items": len(ledger.items),
        "all_of_pm_ask": ledger.all_of_pm_ask,
        "sizing": ledger.sizing_rel,
        "ledger": (dir_ / LEDGER_VIEW_FILE).relative_to(root.resolve()).as_posix(),
        "run_live": live,
    }
    if outcome.get("canvas_conflicts"):
        out["canvas_conflicts"] = outcome["canvas_conflicts"]
    if "note_uncovered" in outcome:
        out["note_uncovered"] = outcome["note_uncovered"]
    if "research_dropped" in outcome:
        out["research_dropped"] = outcome["research_dropped"]
    for key in ("park_reevaluation", "park_reevaluation_error"):
        if key in outcome:
            out[key] = outcome[key]
    if "claimed" in outcome:
        out["claimed"] = outcome["claimed"]
    if "footprint_widened" in outcome:
        out["footprint_widened"] = outcome["footprint_widened"]
    if "footprint_ignored_dropped" in outcome:
        out["footprint_ignored_dropped"] = outcome["footprint_ignored_dropped"]
    if "unwidened" in outcome:
        out["unwidened"] = outcome["unwidened"]
    if "add_writes" in outcome:
        out["add_writes"] = outcome["add_writes"]
    if "widen_row" in outcome:
        out["widen_row"] = outcome["widen_row"]
    if "test_targets" in outcome:
        out["test_targets"] = outcome["test_targets"]
    if "move_widened" in outcome:
        out["move_widened"] = outcome["move_widened"]
    if outcome.get("widened"):
        out["widened"] = outcome["widened"]
    if params.get("stop_after"):
        out["stop_after"] = params["stop_after"]
    if reopened:
        out["reopened"] = True
    if params.get("base_ref"):
        out["base_ref"] = params["base_ref"]
    if outcome.get("post_landing"):
        out["post_landing"] = outcome["post_landing"]
    if "exit_criterion" in outcome:
        out["exit_criterion"] = outcome["exit_criterion"]
    if params.get("widened"):
        from coordinator_core.ops.dispatch_emit import in_run_widen

        recorded = in_run_widen.record_widens(dir_, params["widened"])
        if recorded:
            out["widened"] = out.get("widened", 0) + recorded
        if recorded < len(params["widened"]):
            widen_refused.append({
                "input": "widened",
                "reason": f"{len(params['widened']) - recorded} item(s) not recorded: each must be {{row, path}} "
                          "with a repo-relative path outside the denied prefixes",
            })
    if params.get("withhold_paths"):
        from coordinator_core.ops.dispatch_emit import run_withhold

        out["withhold_paths"] = run_withhold.validate(params["withhold_paths"])
    if params.get("release_withhold"):
        from coordinator_core.ops.dispatch_emit import run_withhold

        out["release_withhold"] = run_withhold.validate(params["release_withhold"])
    if params.get("accept_partial"):
        from coordinator_core.ops.dispatch_emit import run_accept_partial

        out["accept_partial"] = run_accept_partial.validate(params["accept_partial"])
    if params.get("park_rows"):
        from coordinator_core.ops.dispatch_emit import run_park_rows

        out["park_rows"] = run_park_rows.validate(params["park_rows"])
    if params.get("credit_chunks"):
        from coordinator_core.ops.dispatch_emit import run_credit

        out["credit_chunks"] = run_credit.validate(params["credit_chunks"])
    if params.get("order_rows") is not None:
        from coordinator_core.ops.dispatch_emit import run_order

        out["order_rows"] = run_order.validate(params["order_rows"])
    out.update(_unapplied_fields(params))
    if params.get("owned_red"):
        out["owned_red"] = validate_owned_red(params["owned_red"])
    if params.get("pre_existing"):
        out["pre_existing"] = validate_pre_existing(params["pre_existing"])
    if params.get("retract_note"):
        out["retracted_note"] = {"run_id": params["run_id"], "note_id": params["retract_note"]["note_id"].strip()}
    if params.get("retract_row"):
        out["retracted_row"] = {"run_id": params["run_id"], "row_id": params["retract_row"]["row_id"].strip()}
    named = set(params.get("out_of_scope") or ())
    if named:
        out["withheld"] = [w["id"] for w in ledger.withheld if w["id"] in named]
    plan_rel, drifted = pinned_plan_drift(root, ledger.sizing_rel)
    warnings = [_conflict_warning(outcome["canvas_conflicts"])] if outcome.get("canvas_conflicts") else []
    if outcome.get("claim_stranded"):
        warnings.append(outcome["claim_stranded"])
    if drifted:
        out["pin_drift"] = drifted
        warnings.append(
            f"{plan_rel} pinned register row(s) {', '.join(drifted)} that this register no longer matches: "
            "the plan will be pulled on register-pin-drift."
        )
    unclaimed_plan, unclaimed = _unclaimed_rows(root, ledger.sizing_rel, spine=True)
    refire_claims: Optional[tuple[Optional[str], list[str]]] = None
    idle_refusal: Optional[str] = None
    if not live and not landed_sha and not _sizing_shipped(root, ledger.sizing_rel):
        refire_claims = _unclaimed_rows(root, ledger.sizing_rel)
        if refire_claims[0] and not _rows_owe_work(root, ledger.sizing_rel, refire_claims[1]):
            state_label = "runner unproven" if unproven else "run halted" if halted else "run finished"
            idle_refusal = (
                f"{state_label}: no refire offered, no register row is open "
                f"({', '.join(refire_claims[1])} met, waived or deferred), so a ledger re-plan would add no row."
            )
    if added and refire_claims is not None and not idle_refusal and not unproven and not halted:
        halted = _pause_ended_run(root, params["run_id"])
    if unclaimed:
        out["unclaimed_rows"] = unclaimed
        if not idle_refusal:
            warnings.append(
                f"{unclaimed_plan}: no plan row claims register row(s) {', '.join(unclaimed)}"
                + ("" if unproven else
                   ": the refire's ledger re-plan leg adds rows serving them." if not live else
                   ": add a row whose register_rows names them (next.call).")
            )
    refused: list[dict] = list(widen_refused)
    refused.extend(_pipeline_add_paths_fields(outcome)[1])
    if outcome.get("order_refused"):
        out["order_rows"] = [c for c in out.get("order_rows", []) if c not in outcome["order_refused"]]
        refused.append({"input": "order_rows", "reason": f"not a row of the run's plan spine: {', '.join(outcome['order_refused'])}"})
    if params.get("build_only") and not outcome.get("research_dropped"):
        refused.append({"input": "build_only", "reason": "the bound sizing holds no research block to remove"})
    if warnings:
        out["warning"] = " ".join(warnings)
    if landed_sha:
        out["landed"] = landed_sha
        out["note"] = f"run closed landed at {landed_sha[:12]}: every row is met by that commit; no refire is owed."
    elif not live and _sizing_shipped(root, ledger.sizing_rel):
        out["note"] = "run closes: the sizing is shipped, every row is credited, and no refire is owed."
    elif idle_refusal:
        out["note"] = idle_refusal
    elif unproven:
        out.update(_recheck_unproven(params["run_id"]))
    elif not live and not halted and not ledger.sizing_rel and (
        retained := _retained_raw_mint(root, dir_, params["run_id"])
    ):
        out["next"] = retained
        out["note"] = "Revision recorded. Reconcile the original submit receipt and fire registry before continuing this mint."
    elif not live and _cancelled_note(dir_):
        out["note"] = _cancelled_note(dir_)
    elif not live and not (refire_claims and refire_claims[0]) and (
        replay := _owner_lost_replay(root, dir_, params["run_id"])
    ):
        out.update(replay)
    elif not live:
        out.update(_refire(
            ledger.sizing_rel, root, unclaimed=refire_claims, halted=halted,
            named=(
                _named_refire_call(dir_, params["run_id"], params.get("stop_after"), root, ledger.sizing_rel) if halted else None
            ),
        ))
    elif verify_staged(dir_) and not reopen_closed(dir_) and _script_has_late_leg(dir_) is True and _script_has_reopen_leg(dir_) is not False:
        out["judged_in_run"] = True
        out["note"] = (
            "run live, verify already staged: the commit leg's final read has not closed, so the run reopens "
            "verify for this row only (one row-scoped verify call, every other verdict unchanged) and judges "
            "it in this run, with no halt and no second fire."
        )
    elif driver_live and (verify_staged(dir_) or _script_has_late_leg(dir_) is False):
        if _rows_briefed(dir_):
            out["briefed"] = True
        out["will_not_read"] = True
        out["note"] = (
            "run live, its fire driver is running: no leg of this run executes or reads this revision. It is "
            "recorded; revise again after the driver exits to take it into a fresh run."
        )
        refused.append({
            "input": "note" if params.get("note") else "verbatim" if params.get("verbatim") else "revision",
            "reason": "run_will_not_read",
        })
    elif verify_staged(dir_):
        out["lands_on_refire"] = True
        out.update(_refire(ledger.sizing_rel, root))
        out["note"] = (
            "run live, verify already staged: the run's late-row read has passed, so no leg of this run "
            "executes or reads this revision; " + out["note"].replace("run finished: ", "", 1) + " Fire next.call to land it."
        )
    elif _script_has_late_leg(dir_) is False:
        if _rows_briefed(dir_):
            out["briefed"] = True
        out["will_not_read"] = True
        out["lands_on_refire"] = True
        out.update(_refire(ledger.sizing_rel, root))
        out["note"] = (
            "run live, its script has no late-row leg: no leg of this run executes or reads this revision; "
            + out["note"].replace("run finished: ", "", 1) + " Fire next.call to land it."
        )
        refused.append({
            "input": "note" if params.get("note") else "verbatim" if params.get("verbatim") else "revision",
            "reason": "run_will_not_read",
        })
    else:
        if _rows_briefed(dir_):
            out["briefed"] = True
        out["note"] = (
            ("run live, rows already briefed: no row brief reads this revision; " if out.get("briefed") else "run live: ")
            + "the pre-verify late-row leg re-plans it once and runs one bounded executor leg briefed with only "
            "that row, then verify and the ledger-fix leg judge it in this run, with no halt and no second fire."
        )
    if added and live and _staged_ledger_lacks(dir_, added):
        out["not_in_staged_ledger"] = [added]
        out["note"] = (
            f"{out.get('note', '')} Row {added} is on the register and in requirements.md but not in the staged "
            "manifest (no row's register_rows, nor its ledger_item_ids, serves it): only the late-row leg or a refire carries it into work."
        ).strip()
    if unclaimed and live and "next" not in out:
        out["next"] = _add_task_next(unclaimed_plan, unclaimed)
    if params.get("note") and _REQUIREMENT_MODAL.search(params["note"]):
        out["note_mints_no_row"] = "note stored as context; it mints no register row: send it as requirement (with from) to bind it; verbatim only for the PM's words"
    applied = [f"row {added}"] if added else []
    applied += [k for k in _APPLIED_KEYS if out.get(k)]
    if out.get("order_rows") == []:
        applied.append("order_rows")
    if landed_sha:
        applied.append("ledger_verdict")
    verbatim_refused = outcome.get("verbatim_refused")
    if verbatim_refused:
        refused.append({"input": "verbatim", "paths": verbatim_refused["paths"], "reason": verbatim_refused["reason"]})
        out.pop("next", None)
        out["note"] = "verbatim not stored: it names paths outside every footprint and no plan row could cover them; see refused."
    applied += [
        k for k in ("note", "all_of_pm_ask")
        if params.get(k) is not None and params.get(k) != ""
        and not (k == "note" and out.get("will_not_read"))
    ]
    return _mutation_reply(tuple(applied), tuple(refused), params["run_id"], **out)


def _land_on_verdict(
    root: Path, run_id: str, dir_: Path, ledger: Ledger, verdict: Mapping,
) -> tuple[Optional[str], Optional[str]]:
    """`(sha, None)` after closing a halted/resumed run as landed at `verdict["landed_sha"]`, else
    `(None, reason)`; `(None, None)` when the run is not halted/resumed. Closes only when the
    verdict passes `judge` with every row `met` and no open row, and the sha is a verified
    ancestor of HEAD that carries the run's withheld paths (`halted_run_landed._verify`)."""
    from coordinator_core.ops.dispatch_emit import halted_run, halted_run_landed

    marker = halted_run._read(dir_)
    if marker is None or marker.get("status") not in (halted_run.STATUS_HALTED, halted_run.STATUS_RESUMED):
        return None, None
    sha = verdict.get("landed_sha")
    if not isinstance(sha, str) or not sha.strip():
        return None, "verdict names no `landed_sha`: the commit that met the rows"
    judged = judge(ledger, verdict, repo_root=root, note_ids=note_ids(dir_))
    normalized = normalize_verdict(verdict)
    items = normalized.get("items") if isinstance(normalized, Mapping) else None
    if not judged["pass"] or any(not r.get(LATE_NOTE_KEY) for r in judged["open"]) or not isinstance(items, list) or any(
        not isinstance(i, Mapping) or i.get("status") != "met" for i in items
    ):
        return None, "verdict does not pass with every row met: " + (
            "; ".join(f"{f.get('id')}: {f['reason']}" for f in judged["failures"])
            or "a row is open or not met"
        )
    full, problem, _echo = halted_run_landed._verify(root, run_id, [sha.strip().lower()])
    if problem:
        return None, problem
    if not halted_run.mark_landed(dir_, full):
        return None, "halt marker changed under the write; retry"
    if ledger.sizing_rel:
        apply_verdict(root, ledger.sizing_rel, verdict, run_id=run_id, sha=full)
    return full, None


_APPLIED_KEYS = ("widened", "footprint_widened", "unwidened", "add_writes", "test_targets", "widen_row", "move_widened", "research_dropped", "claimed", "stop_after", "base_ref", "exit_criterion", "post_landing", "withhold_paths", "release_withhold", "accept_partial", "park_rows", "credit_chunks", "order_rows", "owned_red", "pre_existing", "retracted_note", "retracted_row", "withheld")
_ORDERING_WORDS = re.compile(r"order|ahead of|before|first|priorit", re.IGNORECASE)
_CHUNK_ID_TOKEN = re.compile(r"\b[A-Za-z]{1,3}\d{1,3}(?:-?[A-Za-z]{1,2})?\b")


def _unapplied_fields(params: Mapping) -> dict:
    """`{unapplied: [{kind: ordering, text, use: order_rows}]}` for a `note` or `verbatim` that names an
    order over a chunk id when the call sent no `order_rows`; `{}` otherwise. Detection only: the text
    is never parsed into an order."""
    if params.get("order_rows") is not None:
        return {}
    found = [
        {"kind": "ordering", "text": text, "use": "order_rows"}
        for text in (params.get("note"), params.get("verbatim"))
        if isinstance(text, str) and _ORDERING_WORDS.search(text) and _CHUNK_ID_TOKEN.search(text)
    ]
    return {"unapplied": found} if found else {}


def _mutation_reply(applied: tuple, refused: tuple, target: str, **fields) -> dict:
    """The reply of a mutating call: `ok` is true only when `applied` is non-empty; a call that
    applied nothing replies `ok:false` with its `refused` rows and an `error`."""
    from coordinator_core.ops.dispatch_emit.run_truth_contract import MutationReply

    reply = MutationReply(applied=applied, refused=refused, target=target)
    out = {**fields, "ok": reply.ok, "applied": list(reply.applied), "refused": list(reply.refused), "target": reply.target}
    if not reply.ok:
        out["error"] = "nothing applied: " + ("; ".join(str(r) for r in refused) or "the revision carried no consumable input")
    return out


def _manifest_served_ids(manifest: object) -> Optional[list]:
    """Register ids the staged manifest's `rows` and `engine_rows` serve through `register_rows`. When no
    row names a register id (an older or register-less manifest) the manifest's `ledger_item_ids`
    instead, as the composed script's `_lateServedParam` falls back; None when neither is a list."""
    if not isinstance(manifest, Mapping):
        return None
    ids: list = []
    for key in ("rows", "engine_rows"):
        for row in manifest.get(key) or ():
            regs = row.get("register_rows") if isinstance(row, Mapping) else None
            if isinstance(regs, list):
                ids.extend(str(r) for r in regs)
    if ids:
        return ids
    staged = manifest.get("ledger_item_ids")
    return staged if isinstance(staged, list) else None


def late_rows(
    repo_root: Path, run_id: str, served: Optional[Sequence[str]] = None,
    judged: Optional[Sequence[str]] = None, rework: Optional[Sequence[str]] = None,
) -> list[str]:
    """Ids of the run's live ledger items no work is held for, in arrival order. With `served` (the
    register ids of the rows the script dispatched) an item is late unless a dispatched row serves it
    or it is withheld; the manifest is not read. Without it, an item no `manifest.json` row (`rows`,
    `engine_rows`) serves through `register_rows` and not withheld; a manifest whose rows name no
    register id falls back to its `ledger_item_ids`; [] with no readable manifest.
    `rework` (register ids whose serving rows produced no change) are subtracted from the served or
    staged set, so they read as late. `judged` (the ids the verify verdict holds) replaces that test:
    an item is late when live, not withheld and not judged; the manifest and `served` are not read.
    Two file reads, no spawn; LedgerRefused on an unsafe run_id or unreadable sizing."""
    dir_ = run_dir(repo_root, run_id)
    if judged is not None:
        staged = judged
    elif served is None:
        try:
            staged = _manifest_served_ids(json.loads((dir_ / "manifest.json").read_text(encoding="utf-8")))
        except (OSError, ValueError, AttributeError):
            return []
    else:
        staged = [*served, *_engine_row_register_ids(repo_root, dir_)]
    ledger = read_ledger(repo_root, dir_)
    if ledger is None:
        return []
    redo = {str(i) for i in rework or ()} if judged is None else set()
    held = {str(i) for i in staged or ()} - redo | {w["id"] for w in ledger.withheld}
    held |= _proof_register_ids(repo_root, dir_)
    return [i.id for i in ledger.items if i.id not in held]


def rework_rows(repo_root: Path, run_id: str, rework: Optional[Sequence[str]]) -> list[str]:
    """The `rework` ids that are live ledger items of the run (not withheld, not served by an installed-build
    proof row), in arrival order: the rows a follow-up execute wave owes. LedgerRefused as `late_rows`."""
    if not rework:
        return []
    dir_ = run_dir(repo_root, run_id)
    ledger = read_ledger(repo_root, dir_)
    if ledger is None:
        return []
    held = {w["id"] for w in ledger.withheld} | _proof_register_ids(repo_root, dir_)
    asked = {str(i) for i in rework}
    return [i.id for i in ledger.items if i.id in asked and i.id not in held]


_INSTALLED_BUILD_RE = re.compile(
    r"(?<!no )(?<!not )(?<!without )(?<!never )\b(?:installed build|reinstall)\b(?! (?:is |are )?(?:not )?(?:needed|required|unnecessary))",
    re.IGNORECASE,
)
_RECHECK_LINE_RE = re.compile(r"^\s*(?:coordinator-invoke|python)\b")


def is_installed_build_proof(row: Mapping) -> bool:
    """True for a plan row whose typed `em_run` is true and whose acceptance names the installed build
    or a reinstall: a proof that can only run after the landing plus a publish. `needs_slot` is not read."""
    if not isinstance(row, Mapping) or row.get("em_run") is not True:
        return False
    acceptance = row.get("acceptance")
    return isinstance(acceptance, str) and _INSTALLED_BUILD_RE.search(acceptance) is not None


def proof_rows(plan_text: str) -> list[dict]:
    """`[{id, register_rows, recheck}]` for each installed-build proof row of the plan's spine; `recheck`
    is the row's first acceptance line starting `coordinator-invoke` or `python`, else the acceptance text."""
    out: list[dict] = []
    for row in _spine_rows(plan_text) or ():
        if not (isinstance(row, Mapping) and row.get("id") and is_installed_build_proof(row)):
            continue
        acceptance = str(row["acceptance"])
        recheck = next(
            (ln.strip() for ln in acceptance.splitlines() if _RECHECK_LINE_RE.match(ln)),
            next((ln.strip() for ln in acceptance.splitlines() if ln.strip()), ""),
        )
        regs = row.get("register_rows")
        out.append({
            "id": str(row["id"]),
            "register_rows": [str(r) for r in regs] if isinstance(regs, list) else [],
            "recheck": recheck,
        })
    return out


def _engine_row_register_ids(root: Path, dir_: Path) -> list[str]:
    """Register ids the run's plan assigns to the staged manifest's `engine_rows` (the script's `served` list
    omits them); empty when the manifest or plan is unreadable."""
    try:
        manifest = json.loads((dir_ / "manifest.json").read_text(encoding="utf-8"))
        engine = {str(r.get("id")) for r in manifest.get("engine_rows") or () if isinstance(r, Mapping)}
    except (OSError, ValueError, AttributeError):
        return []
    sizing_rel = (read_run(dir_) or {}).get("sizing_rel")
    if not (engine and isinstance(sizing_rel, str) and sizing_rel):
        return []
    try:
        plan = _sizing_plan(Path(root), sizing_rel)[1]
        if plan is None:
            return []
        rows = _spine_rows(plan.read_text(encoding="utf-8", errors="replace")) or ()
    except (LedgerRefused, OSError):
        return []
    return [
        str(r) for row in rows if isinstance(row, Mapping) and str(row.get("id")) in engine
        for r in (row.get("register_rows") if isinstance(row.get("register_rows"), list) else ())
    ]


def _proof_register_ids(root: Path, dir_: Path) -> set[str]:
    """Register ids served by an installed-build proof row of the run's plan; empty when no plan resolves."""
    run = read_run(dir_) or {}
    sizing_rel = run.get("sizing_rel")
    if not (isinstance(sizing_rel, str) and sizing_rel):
        return set()
    try:
        plan = _sizing_plan(Path(root), sizing_rel)[1]
        if plan is None:
            return set()
        text = plan.read_text(encoding="utf-8", errors="replace")
    except (LedgerRefused, OSError):
        return set()
    return {r for row in proof_rows(text) for r in row["register_rows"]}


#: `halted.json` kind of a run that ended with live ledger rows no work was dispatched for.
HALT_LEDGER_ROWS_UNSTARTED = "ledger_rows_unstarted"


def halt_unstarted_rows(
    repo_root: Path, run_id: str, served: Optional[Sequence[str]] = None, rework: Optional[Sequence[str]] = None,
) -> list[str]:
    """Halt the run as `ledger_rows_unstarted` when `late_rows` finds live ledger items nothing dispatched for;
    return those ids ([] and no write when none). The marker names the rows in its reason and carries the
    stamped `resume_command`, so the run is a durable pause. A run already halted keeps its marker.
    LedgerRefused on an unsafe run_id."""
    from coordinator_core.ops.dispatch_emit import halted_run

    rows = late_rows(repo_root, run_id, served, rework=rework)
    if not rows:
        return []
    dir_ = run_dir(repo_root, run_id)
    try:
        marker = halted_run.read_strict(dir_)
    except ValueError:
        return rows
    if marker is not None and marker.get("status") == halted_run.STATUS_HALTED:
        return rows
    sizing_rel = (read_run(dir_) or {}).get("sizing_rel")
    halted_run.write_halt_marker(
        dir_,
        halted=HALT_LEDGER_ROWS_UNSTARTED,
        sizing_rel=sizing_rel if isinstance(sizing_rel, str) and sizing_rel else None,
        reason="the run ended with ledger rows never dispatched: " + ", ".join(rows),
    )
    return rows


def _pause_ended_run(root: Path, run_id: str) -> bool:
    """True once a run that ended with no halt marker holds one: a row a revise minted after the run stopped
    reading is a live ledger row nothing serves, so it halts as `ledger_rows_unstarted` instead of ending
    unmarked. A run with any marker (halted, resumed, landed) is left alone; a failed write is False, never a crash."""
    from coordinator_core.ops.dispatch_emit import halted_run

    try:
        if halted_run.read_strict(run_dir(root, run_id)) is not None:
            return False
        return bool(halt_unstarted_rows(root, run_id))
    except (LedgerRefused, ValueError, OSError):
        return False


VERIFY_READ_MARKER = "verify-late-read"
VERIFY_REOPEN_CLOSED_MARKER = "verify-reopen-closed"
#: Per-run `{id, at}` lines: when a row whose anchor holds no time was added.
ROW_ARRIVALS_FILE = "row-arrivals.jsonl"


def verify_staged(dir_: Path) -> bool:
    """True once the run's verify leg has made its late-row read (`verify-late-read` in the run dir,
    written by `workflow.late_rows` with `verify_read: true`): a row revised after that is judged by no
    verify leg of this run. The prompt files are all on disk from mint, so they carry no such signal."""
    return (dir_ / VERIFY_READ_MARKER).is_file()


def reopen_closed(dir_: Path) -> bool:
    """True once the commit leg's final read has closed the verify reopen (`verify-reopen-closed` in the run
    dir, written by `close_reopen`): a row revised after that is judged by no leg of this run."""
    return (dir_ / VERIFY_REOPEN_CLOSED_MARKER).is_file()


def _verdict_basis_bytes(root: Path, dir_: Path) -> bytes:
    """The `verify-late-read` marker's content: `{at, rows: {id: text digest}}`, without `rows` when the ledger cannot be read."""
    try:
        ledger = read_ledger(root, dir_)
    except (LedgerRefused, OSError):
        ledger = None
    ids = None if ledger is None else {item.id: _row_digest({rr.ROW_TEXT: item.text}) for item in ledger.items}
    # Ids before the time, so no id listed can have arrived after it.
    basis: dict = {"at": _now()}
    if ids is not None:
        basis["rows"] = ids
    return (json.dumps(basis) + "\n").encode("utf-8")


def verdict_basis_of(dir_: Path) -> Optional[tuple[datetime, dict[str, str]]]:
    """The time of the run's first verify read and `{id: text digest}` of the rows live then, the value
    `judge(verdict_basis=)` takes; None when the marker is absent or not that JSON shape."""
    try:
        data = json.loads((dir_ / VERIFY_READ_MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("rows"), dict):
        return None
    at = _parse_aware(data.get("at"))
    return None if at is None else (at, {str(k): str(v) for k, v in data["rows"].items()})


def row_arrivals_of(dir_: Path) -> dict[str, str]:
    """`{row id: arrival time}` from the run's `row-arrivals.jsonl`; the last line for an id wins, since a
    dropped row's id can be given to a new row. A torn line is skipped."""
    try:
        lines = (dir_ / ROW_ARRIVALS_FILE).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}
    out: dict[str, str] = {}
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
            out[entry["id"]] = str(entry.get("at") or "")
    return out


def _arrived_after_verdict(
    item: Item, basis: Optional[tuple[datetime, Mapping[str, str]]], arrivals: Optional[Mapping[str, str]],
) -> bool:
    """True when the verdict could not have seen this row (`judge` states the rule)."""
    if basis is None:
        return True
    at, rows = basis
    if rows.get(item.id) != _row_digest({rr.ROW_TEXT: item.text}):
        return True
    arrived = _parse_aware(item.at if item.origin == ORIGIN_REVISION else (arrivals or {}).get(item.id))
    return arrived is not None and arrived > at


def reopen_closed_at_of(dir_: Path) -> Optional[str]:
    """The UTC stamp (`%Y-%m-%dT%H:%M:%SZ`) `close_reopen` wrote, the value `judge(reopen_closed_at=)` takes;
    None when the marker is absent or unreadable and the emitted script may still carry the reopen leg; "" (earlier
    than no arrival, so every omitted row reads closed) when the script is readable and lacks that leg."""
    try:
        stamp = (dir_ / VERIFY_REOPEN_CLOSED_MARKER).read_text(encoding="ascii").strip()
    except (OSError, ValueError):
        stamp = ""
    if stamp:
        return stamp
    return "" if _script_has_reopen_leg(dir_) is False else None


def close_reopen(root: Path, run_id: str) -> bool:
    """Write the run's `verify-reopen-closed` marker (the UTC stamp, atomically); True when written, False
    when the run dir does not exist. Rewriting moves the stamp forward. LedgerRefused on an unsafe run_id."""
    from coordinator_core.atomic_replace import atomic_write_bytes

    dir_ = run_dir(root, run_id)
    if not dir_.is_dir():
        return False
    atomic_write_bytes(dir_ / VERIFY_REOPEN_CLOSED_MARKER, (_now() + "\n").encode("ascii"), preserve_mode=False)
    return True


@register_op(OP_LATE_ROWS)
def _late_rows_handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "workflow.late_rows" (MUTATING only for `verify_read` and `close`): params `run_id`, optional
    `verify_read` (the verify leg's read; stamps `verify-late-read` before reading, so a revise landing
    after the read answers lands_on_refire, or judged_in_run when the script carries the reopen leg),
    optional `served` (register ids of the dispatched rows), `rework` (register ids whose serving rows
    produced no change: read as late and echoed as `rework_rows`), `after_verify` (the read after the verify
    verdict: needs `judged`, never halts the run), `judged` (ids the verify verdict holds: an id is late
    when live, not withheld, not judged) and `close` (with `after_verify`: stamps `verify-reopen-closed`
    before reading, so a revise landing after it answers lands_on_refire).
    Replies `{late_rows: [id], rework_rows: [id]}`; a refused request replies `{"error": str}`."""
    if repo_root is None:
        return {"error": f"{OP_LATE_ROWS} requires repo_root"}
    refusal = validate_params(
        OP_LATE_ROWS, params,
        (
            Field("run_id", "nonempty_str", required=True), Field("verify_read", "bool"), Field("served", "str_list"),
            Field("after_verify", "bool"), Field("judged", "str_list"), Field("rework", "str_list"), Field("close", "bool"),
        ),
        strict=True,
    )
    if refusal is not None:
        return refusal
    if params.get("after_verify") and params.get("judged") is None:
        return {"error": f"{OP_LATE_ROWS}: after_verify needs judged (the ids the verify verdict holds)"}
    if params.get("close") and not params.get("after_verify"):
        return {"error": f"{OP_LATE_ROWS}: close needs after_verify"}
    try:
        root = main_worktree_root(Path(repo_root))
        run_id, served, rework = params["run_id"], params.get("served"), params.get("rework")

        def _reply(rows: list[str]) -> dict:
            return {LATE_ROWS_FIELD: rows, REWORK_ROWS_FIELD: rework_rows(root, run_id, rework)}

        dir_ = run_dir(root, run_id)
        if params.get("close"):
            close_reopen(root, run_id)
        if params.get("verify_read") and dir_.is_dir():
            from coordinator_core.atomic_replace import atomic_write_bytes

            # The first basis stays: a newer one would let an earlier verdict cover a row it never saw.
            if not (dir_ / VERIFY_READ_MARKER).exists():
                atomic_write_bytes(dir_ / VERIFY_READ_MARKER, _verdict_basis_bytes(root, dir_), preserve_mode=False)
            # invariant: only this read pauses the run (the execute-time read precedes `_lateLeg` adopting
            # rows); a script carrying the late leg may still serve them, a script not yet written (None) cannot.
            if _script_has_late_leg(dir_) is not True:
                try:
                    return _reply(halt_unstarted_rows(root, run_id, served, rework))
                except OSError:
                    return _reply(late_rows(root, run_id, served, rework=rework))
        return _reply(late_rows(root, run_id, served, params.get("judged"), rework))
    except LedgerRefused as exc:
        return {"error": str(exc)}


_LATE_LEG_MARKER = "_lateLeg = async (_ids) =>"
LATE_LEG_WITNESS_FILE = "late-leg-witness"


def write_late_leg_witness(dir_: Path, carries: bool) -> None:
    """Record in the run dir `dir_` whether the emitted script carries the late-row leg; the witness
    outranks the script text in `_script_has_late_leg`. Overwrites any earlier witness."""
    from coordinator_core.atomic_replace import atomic_write_bytes

    dir_.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(dir_ / LATE_LEG_WITNESS_FILE, b"1\n" if carries else b"0\n", preserve_mode=False)


def _script_has_late_leg(dir_: Path) -> Optional[bool]:
    """True/False whether the run's emitted script carries the late-row leg; a written witness wins
    over the script text; None with no witness and no readable script (a run not yet emitted), which
    keeps the promise."""
    from coordinator_core.ops.dispatch_emit.halt_resume_build import COMPOSED_SCRIPT_FILE

    try:
        witness = (dir_ / LATE_LEG_WITNESS_FILE).read_text(encoding="ascii").strip()
    except (OSError, ValueError):
        witness = ""
    if witness in ("0", "1"):
        return witness == "1"
    try:
        return _LATE_LEG_MARKER in (dir_ / COMPOSED_SCRIPT_FILE).read_text(encoding="utf-8")
    except OSError:
        return None


_REOPEN_LEG_MARKER = "_reopenPass = async"


def _script_has_reopen_leg(dir_: Path) -> Optional[bool]:
    """True/False whether the run's emitted script text carries the row-only reopen leg; None with no readable
    script (a run not yet emitted), which keeps the promise."""
    from coordinator_core.ops.dispatch_emit.halt_resume_build import COMPOSED_SCRIPT_FILE

    try:
        return _REOPEN_LEG_MARKER in (dir_ / COMPOSED_SCRIPT_FILE).read_text(encoding="utf-8")
    except OSError:
        return None


def _rows_briefed(dir_: Path) -> bool:
    """True once the run's stage manifest lists rows with composed briefs: later revisions reach no brief."""
    try:
        rows = json.loads((dir_ / "manifest.json").read_text(encoding="utf-8")).get("rows")
    except (OSError, ValueError, AttributeError):
        return False
    return any(isinstance(r, dict) and r.get("brief_path") for r in rows or ())


def _staged_ledger_lacks(dir_: Path, item: str) -> bool:
    """True when the run's staged `manifest.json` has no row serving `item` through `register_rows`
    (`_manifest_served_ids`); False when no manifest is staged or it is unreadable."""
    try:
        staged = _manifest_served_ids(json.loads((dir_ / "manifest.json").read_text(encoding="utf-8")))
    except (OSError, ValueError, AttributeError):
        return False
    return staged is not None and item not in staged


#: Plan statuses `bind_plan` accepts: approved, or past it with work still to run.
BIND_PLAN_STATUSES = ("approved", "executing", "landed")
_RAW_ASK_EMIT_PARAMS = ("ask", "ask_source", "route_preference", "em_rationale", "em_size", "_bind_chain_carry", "preminted_run_id", "reserved_run_id")


def _bind_plan(root: Path, params: dict) -> dict:
    """`workflow.revise {run_id, bind_plan}`: record the approved plan's sizing on a minted-only run's token and
    emit that sizing's own run (a sizing-bound run is a `warp-` id: an `ask-` id never re-emits as one), whose
    script resumes the plan. Refuses (nothing written) a run that is not minted-only, a plan outside
    `docs/plans`, not approved or without `sizing_object`, and any other revise key.
    Replies `{ok, run_id, plan_bound: {plan, sizing}, bound_run_id, bound_script, next}`."""
    from coordinator_core.frontmatter.primitives import read_fm_field_unquoted, split_frontmatter
    from coordinator_core.ops.dispatch_emit import minted_run, run_token

    run_id = params["run_id"]
    others = sorted(k for k in params if k not in ("run_id", "bind_plan", "from"))
    if others:
        return {"error": f"workflow.revise bind_plan takes only run_id (and from); drop {', '.join(others)}"}
    try:
        record = run_dir(root, run_id)
    except LedgerRefused as exc:
        return {"error": f"workflow.revise bind_plan: {exc}"}
    if not minted_run.is_minted_only(record):
        return {"error": f"workflow.revise bind_plan: run {run_id} is not minted-only (no run record, or it has moved past minted)"}
    plan = contained_path(root / str(params["bind_plan"]), [root / "docs" / "plans"])
    if plan is None or not plan.is_file():
        return {"error": f"workflow.revise bind_plan: {params['bind_plan']!r} is not a plan file under docs/plans"}
    try:
        split = split_frontmatter(plan.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n"))
    except OSError as exc:
        return {"error": f"workflow.revise bind_plan: cannot read the plan: {exc}"}
    status = read_fm_field_unquoted(split.fm_text, "status") if split else None
    if status not in BIND_PLAN_STATUSES:
        return {"error": f"workflow.revise bind_plan: plan status is {status!r}, not one of {', '.join(BIND_PLAN_STATUSES)}"}
    sizing = read_fm_field_unquoted(split.fm_text, "sizing_object")
    if not sizing or sizing == "null":
        return {"error": "workflow.revise bind_plan: the plan carries no sizing_object to bind"}
    sizing = run_token.normalize_sizing_rel(root, sizing)
    if not _sizing_path_exists(root, sizing):
        return {"error": f"workflow.revise bind_plan: the plan's sizing_object {sizing} is not a readable sizing"}
    try:
        with run_token._patient():
            token_rec = run_token._read_rec(root, run_id)
    except run_token.TokenUnreadable as exc:
        return {"error": f"workflow.revise bind_plan: {exc}"}
    if token_rec is None:
        return {"error": f"workflow.revise bind_plan: run {run_id} holds no run token to bind"}
    held = token_rec.get("sizing_rel")
    if held and run_token.normalize_sizing_rel(root, str(held)) != sizing:
        return {"error": f"workflow.revise bind_plan: the token is already bound to {held}, not {sizing}"}
    from coordinator_core.ops.dispatch_emit.op import _dispatch_emit

    recorded = _recorded_emit_params(root, run_id) or {}
    emit_params = {k: v for k, v in recorded.items() if k not in _RAW_ASK_EMIT_PARAMS}
    emit_params.update(sizing_path=sizing, target_root=Path(root).as_posix())
    try:
        emitted = _dispatch_emit(emit_params, repo_root=root)
    except Exception as exc:  # noqa: BLE001 - the emit's refusal types vary; the reply names it
        return {"error": f"workflow.revise bind_plan: the sizing emit raised {type(exc).__name__}: {exc}"}
    if not isinstance(emitted, dict) or emitted.get("error") or not emitted.get("run_id"):
        return {"error": f"workflow.revise bind_plan: the sizing emit refused: {emitted}"}
    if not held and not run_token.bind_sizing(root, run_id, sizing):
        written = emitted.get("path")
        if isinstance(written, str):
            Path(written).unlink(missing_ok=True)
        return {"error": f"workflow.revise bind_plan: could not record {sizing} on the token of {run_id}"}
    plan_rel = plan.resolve().relative_to(Path(root).resolve()).as_posix()
    return {
        "ok": True, "run_id": run_id, "plan_bound": {"plan": plan_rel, "sizing": sizing},
        "bound_run_id": emitted["run_id"], "bound_script": emitted.get("path"),
        "next": {"call": "dispatch.minted_run", "params": {"run_id": emitted["run_id"], "action": "start"}},
    }


def _newest_json_object(paths: Iterable[Path]) -> Optional[dict]:
    """The newest-modified readable non-empty JSON object among `paths`, else None."""
    def _mtime(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    for path in sorted(paths, key=_mtime, reverse=True):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data:
            return data
    return None


def _recorded_emit_params(root: Path, run_id: str) -> Optional[dict]:
    """The `dispatch.emit` params the minted run was emitted with: a deferred emit's `defer-params-*.json`
    naming it as `preminted_run_id`/`reserved_run_id`, else its `*.carry.json` plus the ask from its
    `relayed-ask.md`; None when neither is recorded. Trap: the carry holds no ask text."""
    named = []
    try:
        spills = list((root / "scratch" / "warp").glob("defer-params-*.json"))
    except OSError:
        spills = []
    for path in spills:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and run_id in (data.get("preminted_run_id"), data.get("reserved_run_id")):
            named.append(path)
    found = _newest_json_object(named)
    if found is not None:
        return found
    dir_ = run_dir(root, run_id)
    carry = _newest_json_object(list(dir_.glob("*.carry.json"))) if dir_.is_dir() else None
    if carry is None:
        return None
    try:
        ask = (dir_ / "relayed-ask.md").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return {**carry, "ask": ask, "ask_source": "relayed"} if ask else None


def _sizing_path_exists(root: Path, sizing_rel: str) -> bool:
    try:
        return _sizing_path(root, sizing_rel).is_file()
    except LedgerRefused:
        return False


def _sizing_plan(root: Path, sizing_rel: Optional[str]) -> tuple[Optional[str], Optional[Path], str]:
    """`(plan_rel, plan path, sizing text)` for the sizing's `plan:` edge; `(None, None, "")` when
    the sizing or its plan is unreadable. File reads only."""
    if not sizing_rel:
        return None, None, ""
    import yaml

    try:
        sizing_text = _sizing_path(root, sizing_rel).read_text(encoding="utf-8")
        sizing = _yaml_safe_load(sizing_text)
    except (LedgerRefused, OSError, yaml.YAMLError):
        return None, None, ""
    edge = sizing.get("plan") if isinstance(sizing, dict) else None
    if not (isinstance(edge, str) and edge.strip()):
        return None, None, ""
    edge = edge.strip()
    plans = [Path(root) / "docs" / "plans"]
    plan = contained_path(Path(root) / edge, plans)
    if plan is not None and plan.is_file():
        return edge, plan, sizing_text
    found = _relocated_plan(Path(root), edge, sizing_rel, plans)
    if found is None:
        return None, None, ""
    return found[0], found[1], sizing_text


def _relocated_plan(
    root: Path, edge: str, sizing_rel: str, plans: list[Path]
) -> Optional[tuple[str, Path]]:
    """The plan a stale sizing `plan:` edge meant: the edge's file name directly under `docs/plans/` or
    under its `YYYY-MM/` folder, accepted only when its text names `sizing_rel`, so a same-named
    unrelated plan is never adopted. At most two stat calls and one read."""
    name = Path(edge.replace("\\", "/")).name
    sizing_name = Path(sizing_rel.replace("\\", "/")).name
    for rel in (f"docs/plans/{name}", f"docs/plans/{name[:7]}/{name}"):
        cand = contained_path(root / rel, plans)
        if cand is None or not cand.is_file():
            continue
        try:
            text = cand.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if sizing_name in text:
            return rel, cand
    return None


def pinned_plan_drift(root: Path, sizing_rel: Optional[str]) -> tuple[Optional[str], list[str]]:
    """`(plan_rel, ids)` of the register rows the sizing's plan pinned (`register_claims.pins`)
    whose text no longer matches; `(None, [])` when there is no readable plan or nothing drifted."""
    edge, plan, _ = _sizing_plan(root, sizing_rel)
    if plan is None:
        return None, []
    from coordinator_core.frontmatter.primitives import split_frontmatter

    split = split_frontmatter(plan.read_text(encoding="utf-8", errors="replace"))
    drift = rr.plan_pin_drift(split.fm_text, root) if split is not None else []
    return (edge, [d["id"] for d in drift]) if drift else (None, [])


def _unclaimed_rows(
    root: Path, sizing_rel: Optional[str], spine: bool = False,
) -> tuple[Optional[str], list[str]]:
    """`(plan_rel, register row ids the plan's register_claims omit)` for the sizing's `plan:` edge;
    `(None, [])` when the sizing has no readable plan claiming it. `spine=True` also names the rows no
    spine row claims through `register_rows` (workflow.revise's report; the gates and the refire's re-plan
    leg keep the frontmatter answer). File reads only."""
    edge, plan, sizing_text = _sizing_plan(root, sizing_rel)
    if plan is None:
        return None, []
    from coordinator_core.ops.dispatch_emit.ask_stage import scaffold_markers
    from coordinator_core.roadmap.prep_gate import plan_frontmatter

    plan_text = plan.read_text(encoding="utf-8", errors="replace")
    if scaffold_markers(plan_text):
        return None, []
    claims = plan_frontmatter(plan_text).get("register_claims")
    if not isinstance(claims, dict) or claims.get("sizing") != sizing_rel or not isinstance(claims.get("rows"), list):
        return None, []
    register = rr.read_register(sizing_text)
    if register is None:
        return None, []
    claimed = {str(r) for r in claims["rows"]}
    ruled_out = ruled_out_ids(register.rows)
    omitted = set(rr.unclaimed_ids(register.rows, claimed, exclude=ruled_out))
    spine_rows = _spine_rows(plan_text) if spine else None
    if spine_rows is not None:
        omitted |= set(rr.spine_unclaimed_ids(register.rows, spine_rows, exclude=ruled_out))
    missing = [str(r[rr.ROW_ID]) for r in register.rows if str(r.get(rr.ROW_ID)) in omitted]
    return (edge, missing) if missing else (None, [])


def _spine_rows(plan_text: str) -> Optional[list]:
    """The plan's `plan-tasks` spine rows, or None when the plan has no readable spine (a plan not yet
    written out claims through its frontmatter alone). A plan whose spine parses to a non-empty list of
    rows reads through the engine's process memo (`spine_read.load_rows_memo`, read-only: never mutate
    the result); any other shape re-parses so malformed and empty spines keep their historic result."""
    import yaml

    from coordinator_core.frontmatter.body_blocks import LocateStatus, locate_fenced_block
    from coordinator_core.ops.dispatch_emit.spine_read import load_rows_memo

    memo = load_rows_memo(plan_text)
    if memo.status is LocateStatus.LOCATED and memo.rows:
        return _unglued_acceptance(memo.rows)
    if memo.status is LocateStatus.ABSENT:
        return None
    try:
        located = locate_fenced_block(plan_text)
        rows = _yaml_safe_load(located.body) if located.status is LocateStatus.LOCATED else None
    except yaml.YAMLError:
        return None
    return _unglued_acceptance(rows) if isinstance(rows, list) else None


def _unglued_acceptance(rows: list) -> list:
    """`rows` with any glued prompt pointer off each `acceptance`: `rows` itself when none carries one,
    else a new list whose changed rows are copies."""
    out = [
        {**row, "acceptance": strip_glued_pointers(row["acceptance"])}
        if isinstance(row, Mapping) and isinstance(row.get("acceptance"), str)
        and strip_glued_pointers(row["acceptance"]) != row["acceptance"]
        else row
        for row in rows
    ]
    return out if any(a is not b for a, b in zip(out, rows)) else rows


def _add_task_next(plan_rel: str, rows: Sequence[str]) -> dict:
    """`next` for register rows no plan row claims: the `plan.tasks.mutate` add-task call whose task
    carries `register_rows`; its `<...>` fields are the caller's to fill (writes are not knowable from a
    requirement text, so the engine never authors the row)."""
    task = {
        "id": "<next id>", "title": "...", "change_kind": "<kind>", "surface": "<path>",
        "writes": ["<path>"], "register_rows": list(rows), "disposition": "open",
    }
    call = "coordinator-invoke plan.tasks.mutate '" + json.dumps(
        {"verb": "add-task", "plan_path": plan_rel, "task": task}, separators=(",", ":")
    ).replace("'", "'\\''") + "'"
    return {"kind": "add-task", "call": call}


_REQUIREMENT_MODAL = re.compile(r"\b(must|has to|needs? to|required|should|shall)\b", re.IGNORECASE)


def _sizing_shipped(root: Path, sizing_rel: Optional[str]) -> bool:
    """True when the sizing's status is `shipped`: the fire gate refuses it, so no refire may be named.
    A revise that adds a row reopens the sizing to `routed` before this reads."""
    if not sizing_rel:
        return False
    import yaml

    try:
        doc = _yaml_safe_load(_sizing_path(root, sizing_rel).read_text(encoding="utf-8"))
    except (LedgerRefused, OSError, yaml.YAMLError):
        return False
    return isinstance(doc, dict) and doc.get("status") == "shipped"


def _run_driven(root: Path, run_id: str, sizing_rel: Optional[str], halted: bool, run_token) -> bool:
    """True when any Workflow drives the run: a fresh stage receipt, an unredeemed run token, a started
    run's non-terminal stage record under a live owner with fresh activity (no token needed; not when the
    records prove no runner), or another run's unredeemed token for the run's sizing (a refire carries its own run id). A run
    no fire started is driven only by a fire or by the launcher it was submitted under (`_launcher_working`), never by a token. A halted
    run is never driven: its receipt is its last fire's, nothing reads its token, and a sibling's
    briefs are not its own. Record and transcript reads only: no spawn."""
    from coordinator_core.warm import live_runs

    if halted:
        return False
    from coordinator_core import warp_live

    if warp_live._fire_hosts_run(root, run_id) or _exited_fire_owner_live(root, run_id):
        return True
    if not _run_never_started(root, run_id):
        if live_runs.run_is_live(root, run_id):
            return True
        if run_token.is_live(root, run_id) and not _token_not_a_runner(root, run_id) and _token_owner_witnessed(root, run_id):
            return True
        if not _token_not_a_runner(root, run_id) and live_runs.run_stage_live(root, run_id):
            return True
    else:
        return _launcher_working(root, run_id)
    if not sizing_rel:
        return False
    want = run_token.normalize_sizing_rel(root, sizing_rel)
    try:
        return any(
            record["run_id"] != run_id
            and run_token.normalize_sizing_rel(root, str(record.get("sizing_rel") or "")) == want
            and not _run_never_started(root, record["run_id"])
            and not _token_not_a_runner(root, record["run_id"])
            and _token_owner_witnessed(root, record["run_id"])
            for record in run_token.live_records(root)
        )
    except OSError:
        return False


def _launcher_working(root: Path, run_id: str) -> bool:
    """True when the Workflow the run was submitted under was launched and has not ended: its
    submission joins a launch record, or the submitting call's launch result, and the harness has
    reported neither a terminal task nor an exited owner. A missing or unreadable submission,
    launch or transcript answers False."""
    try:
        from coordinator_core import warp_live

        submission = warp_live._read_json(warp_live._submission_path(root, run_id)) or {}
        session_id, script = submission.get("session_id"), submission.get("script_path")
        transcript = submission.get("transcript_path")
        if not all(isinstance(value, str) and value for value in (session_id, script, transcript)):
            return False
        tail = warp_live._tail(transcript)
        if not tail:
            return False
        tool_use_id = submission.get("tool_use_id")
        submitted_at = float(submission.get("submitted_at") or 0)
        dirs = warp_live._launch_dirs(None)
        launched = bool(warp_live._own_launch_ids(session_id, script, dirs, tool_use_id, submitted_at))
        # The capture leaves a launch `pending` until a later Workflow call; the transcript has it at once.
        if not launched and isinstance(tool_use_id, str) and tool_use_id:
            seen = tail if tool_use_id in tail else warp_live._earlier_lines(transcript, tool_use_id) + "\n" + tail
            launched = warp_live._launch_task_id(seen, tool_use_id) is not None
        return launched and warp_live._run_ended(
            session_id, script, transcript, submitted_at, dirs, tool_use_id
        ) is None
    except Exception:  # noqa: BLE001 -- unproven is not working
        return False


def _run_never_started(root: Path, run_id: str) -> bool:
    """True when the run's stage record shows no fire ever started it: `run-stage.json` reads stage
    `minted` with no `plan_started_at` and no `phase`, or the run has an emitted-script receipt
    whose `fire` is null and no stage record. A missing or unreadable record answers False
    (unknown is not unstarted)."""
    try:
        directory = record_dir(root, run_id)
        try:
            stage = json.loads((directory / "run-stage.json").read_bytes())
        except FileNotFoundError:
            stage = None
        if isinstance(stage, dict):
            return stage.get("stage") == "minted" and not stage.get("plan_started_at") and "phase" not in stage
        if stage is not None:
            return False
        receipt = json.loads((root / "scratch" / "warp" / (run_id + ".workflow.mjs.emitted.json")).read_bytes())
        return isinstance(receipt, dict) and receipt.get("fire") is None
    except Exception:  # noqa: BLE001 -- unknown is not unstarted
        return False


def _resumer_driving(root: Path, run_id: str, dir_: Path, halted_run) -> bool:
    """True when the run's marker is `resumed` and a live headless fire executes it: the resume is driving
    the run, so it is live, not halted. A `halted` marker stamped by `dispatch.resume_paused` whose resume
    fire is now live is superseded to `resumed` first. Registry and marker reads; any other marker answers False."""
    marker = halted_run._read(dir_)
    if bool(marker) and marker.get("status") == halted_run.STATUS_HALTED:
        return halted_run.supersede_if_resume_fire_live(root, run_id)
    return bool(marker) and marker.get("status") == halted_run.STATUS_RESUMED and (
        halted_run.fire_live(root, run_id) or _exited_fire_owner_live(root, run_id)
    )


def _fire_driver_proven_live(root: Path, run_id: str) -> bool:
    """True only when a fire record naming `run_id` carries a pid and a pid birth that `owner_alive` reads live
    on both (basis `pid+birth`). Unlike `halted_run.fire_live`, an unreadable registry, a record with no pid or
    no birth, and a descendant-only signal answer False. Registry reads, no spawn; a failed read answers False."""
    try:
        from coordinator_core.warm.owner_liveness import owner_alive

        from coordinator_core.ops.dispatch_emit import halted_run

        records = halted_run._fire_records(Path(root))
        for record in records if isinstance(records, list) else ():
            if not halted_run.fire_record_matches_run(record, run_id):
                continue
            pid, birth = record.get("pid"), record.get("pid_birth")
            if type(birth) not in (int, float) or not isinstance(pid, int) or isinstance(pid, bool):
                continue
            verdict = owner_alive(pid=pid, pid_birth=birth)
            if verdict.state == "live" and verdict.basis == "pid+birth":
                return True
    except Exception:  # noqa: BLE001 -- unproven is not live
        return False
    return False


def _exited_fire_owner_live(root: Path, run_id: str) -> bool:
    """True when a fire record stored `exited` for `run_id` has an owner `owner_alive` reads live; a failed read answers False."""
    try:
        from coordinator_core.ops.dispatch_emit import run_cancel

        return run_cancel.run_has_exited_record_with_live_owner(root, run_id)
    except Exception:  # noqa: BLE001 -- unknown leaves the stored verdict standing
        return False


def _token_owner_witnessed(root: Path, run_id: str) -> bool:
    """True when the run's token names a session that is live now, or a headless fire with a live driver
    hosts the run. A token inside its TTL with no such witness is not a live owner; a missing record or a
    read failure answers False."""
    try:
        from coordinator_core import warp_live
        from coordinator_core.ops.dispatch_emit import run_token
        from coordinator_core.warm import live_runs

        record = run_token._read_rec(root, run_id) or {}
        submission = warp_live._read_json(warp_live._submission_path(root, run_id)) or {}
        session_id = record.get("session_id") or submission.get("session_id")
        return live_runs.owner_live(session_id) or warp_live._fire_hosts_run(root, run_id)
    except Exception:  # noqa: BLE001 -- no witness is not a live owner
        return False


def _token_not_a_runner(root: Path, run_id: str) -> bool:
    """True when an unredeemed token proves no runner: the run holds an abandoned-at-minted halt
    marker, an ended marker newer than its token, a fully exited fire registry, or `warp_live.runner_unproven`. A read failure answers False (unknown is not dead)."""
    try:
        from coordinator_core import warp_live
        from coordinator_core.ops.dispatch_emit import run_token

        record = run_token._read_rec(root, run_id)
        if record is not None and run_token._predates_halt(root, record):
            return True  # minted before the run ended (halted, superseded, landed, closed): its driver is gone
        return _fire_worker_exited(root, run_id) or warp_live.run_has_no_runner(root, run_id)
    except Exception:  # noqa: BLE001 -- unknown never reports a run dead
        return False


def _fire_worker_exited(root: Path, run_id: str) -> bool:
    """True when the fire registry holds a record for `run_id` and every one is `exited`: the worker
    is gone, so the run is dead. Include staged children and guard against a live successor
    of their intake fire. Registry reads only; a read failure answers False."""
    try:
        from coordinator_core.ops.workflow_fire import fire

        records = fire._list_records(fire._registry_dir(str(root)))
    except Exception:  # noqa: BLE001 -- unknown never reports a run dead
        return False
    child_name = f"{run_id}.workflow.mjs"
    staged_name = re.compile(rf"{re.escape(run_id)}\.staged-[0-9a-f]{{64}}\.workflow\.mjs")
    child_dir = root / "scratch" / "warp"
    matched = [
        record for record in records
        if record.get("run_id") == run_id or any(
            child.parent == child_dir
            and (child.name == child_name or staged_name.fullmatch(child.name))
            for path in (record.get("child_workflows") or ())
            if isinstance(path, str)
            for child in (Path(path),)
        )
    ]
    intake_ids = {record["run_id"] for record in matched if record.get("run_id")}
    from coordinator_core.ops.dispatch_emit.run_cancel import exited_owner_live

    return (
        bool(matched)
        and all(record.get("state") == "exited" and not exited_owner_live(record) for record in matched)
        and not any(
            record.get("run_id") in intake_ids and record.get("state") != "exited"
            for record in records
        )
    )


def _rows_owe_work(root: Path, sizing_rel: Optional[str], ids: Sequence[str]) -> bool:
    """True when any register row in `ids` is open, partial, or met without `wired: true`: work a
    refire's ledger re-plan leg could add a row for. An unreadable register answers True (the
    refire path stands)."""
    try:
        register = rr.read_register(_sizing_plan(root, sizing_rel)[2])
    except (LedgerRefused, OSError):
        return True
    if register is None:
        return True
    want = {str(i) for i in ids}
    for row in register.rows:
        if str(row.get(rr.ROW_ID)) not in want:
            continue
        status = row.get(rr.ROW_STATUS)
        if status in (rr.STATUS_OPEN, rr.STATUS_PARTIAL) or (
            status == rr.STATUS_MET and row.get(rr.ROW_WIRED) is not True
        ):
            return True
    return False


def _own_token_unproven(root: Path, run_id: str, run_token) -> bool:
    """True when the run's own token is unredeemed and `warp_live.runner_unproven` says no runner is
    proven, with no abandoned-at-minted halt marker: the run may still be live, so it is not finished."""
    try:
        from coordinator_core import warp_live
        from coordinator_core.ops.dispatch_emit import halted_run
        from coordinator_core.ops.warp_run_deliverable import ABANDONED_AT_MINTED

        if not run_token.is_live(root, run_id):
            return False
        marker = halted_run.read_strict(record_dir(root, run_id))
        if marker and ABANDONED_AT_MINTED in (marker.get("halted"), marker.get(halted_run.HALT_REASON_FIELD)):
            return False
        if _fire_worker_exited(root, run_id):
            return False
        return bool(warp_live.runner_unproven(root, run_id))
    except Exception:  # noqa: BLE001 -- unknown never words a run unproven
        return False


RECHECK_AFTER_SECONDS = 120


def _retained_raw_mint(root: Path, directory: Path, run_id: str) -> dict | None:
    """A minted stage with an emitted handle can precede the first fire record."""
    script = root / "scratch" / "warp" / (run_id + ".workflow.mjs")
    try:
        stage = json.loads((directory / "run-stage.json").read_bytes())
        if not isinstance(stage, dict) or stage.get("stage") != "minted":
            return None
        receipt = json.loads(script.with_suffix(".mjs.emitted.json").read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(receipt, dict) or receipt.get("fire") is not None:
        return None
    digest = receipt.get("sha256")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return None
    return {"kind": "reconcile_mint", "run_id": run_id, "script_path": str(script), "expected": digest}


def _recheck_unproven(run_id: str) -> dict:
    """`{next, note}` for a run whose runner is unproven: no refire (it may still be live, and a
    refire would run it twice), no application of the revision, and a re-check once the stage record settles."""
    return {
        "next": {
            "kind": "recheck", "run_id": run_id, "after_seconds": RECHECK_AFTER_SECONDS,
            "check": "run-stage.json: stage past minted or plan_started_at set means a runner is live; "
                     "otherwise the run is dead and the revise refires it",
        },
        "note": (
            "runner unproven: no runner is proven for this run and this revision will not be applied to it; "
            f"no refire is offered (the run may still be live). Re-check in {RECHECK_AFTER_SECONDS}s."
        ),
    }


def _parked_successor_reply(
    root: Path, params: dict, successor: str, ledger: Ledger, dir_: Path, added: Optional[str],
) -> dict:
    """Reply of a `stop_after` revise on a staged run: the parked successor, its park source, and `next`, the
    engine-ask call that emits the successor under its reserved id (never `_named_refire_call`, whose
    `resume_in_place` replays a stored script the successor lacks). The staged run is not touched."""
    import json

    from coordinator_core.ops.dispatch_emit.ask_contract import stop_after_source
    from coordinator_core.warp_fire import SUBMIT_WORKFLOW_NAME

    args = {"sizing": ledger.sizing_rel, "stop_after": STOP_AFTER_PLAN, "preminted_run_id": successor}
    call = f"Workflow({{name: {json.dumps(SUBMIT_WORKFLOW_NAME)}, args: {json.dumps(args)}}})"
    refire = _refire(ledger.sizing_rel, root, named=call)
    applied = ([f"row {added}"] if added else []) + ["stop_after"]
    return _mutation_reply(
        tuple(applied), (), params["run_id"],
        run_id=params["run_id"], item=added, items=len(ledger.items), sizing=ledger.sizing_rel,
        all_of_pm_ask=ledger.all_of_pm_ask, run_live=None, stop_after=STOP_AFTER_PLAN, successor=successor,
        park_source=stop_after_source(root, successor),
        ledger=(dir_ / LEDGER_VIEW_FILE).relative_to(root.resolve()).as_posix(), next=refire["next"],
        note=(
            f"run {params['run_id']} has staged and is untouched: successor {successor} parks after plan; "
            "fire next.call to emit it."
        ),
    )


def _cancelled_note(dir_: Path) -> Optional[str]:
    """The reply note for a revision recorded on a run `workflow.cancel` stopped: no refire call resumes it, so none
    is returned; the owner passes `reopen` to continue the run in place (Example-Game-Repo 3c561b), or fires the sizing fresh."""
    from coordinator_core.ops.dispatch_emit import run_cancel

    if run_cancel.cancelled_refusal(dir_) is None:
        return None
    return ("Revision recorded on a cancelled run: no refire resumes it. To continue this run in place, keeping its "
            "plan, writes and revisions, send workflow.revise with `reopen: \"<reason>\"`; or fire the sizing fresh.")


def _sizing_has_research(root: Path, sizing_rel: str) -> bool:
    """True when the sizing carries a non-empty `research` mapping (the submit gate's own test); an unreadable sizing is False."""
    import yaml

    try:
        doc = _yaml_safe_load(_sizing_path(root, sizing_rel).read_text(encoding="utf-8"))
    except (LedgerRefused, OSError, yaml.YAMLError):
        return False
    research = doc.get("research") if isinstance(doc, dict) else None
    return isinstance(research, dict) and bool(research)


def _sized_xs_halt_call(dir_: Path) -> Optional[str]:
    """The `next_action.call` of the run's own halt record when it is a sized-XS halt, else None.

    The clear call that record names is the one call that continues the run, so a revise names it too."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import SIZED_XS_FIELD

    try:
        marker = halted_run.read_strict(Path(dir_))
    except (OSError, ValueError):
        return None
    if not isinstance(marker, dict) or marker.get(SIZED_XS_FIELD) is not True:
        return None
    action = marker.get("next_action")
    call = action.get("call") if isinstance(action, dict) else None
    return call if isinstance(call, str) and call.strip() else None


def _halted_unsized(dir_: Path) -> bool:
    """True when the run's halt marker records no sizing: submit refuses to resume such a run (`named_halt_sizing`)."""
    from coordinator_core.ops.dispatch_emit import halted_run

    try:
        marker = halted_run.read_strict(Path(dir_))
    except (OSError, ValueError):
        return False
    return (isinstance(marker, dict) and marker.get("status") in (halted_run.STATUS_HALTED, halted_run.STATUS_RESUMED)
            and not str(marker.get("sizing_rel") or "").strip())


def _named_refire_call(
    dir_: Path, run_id: str, stop_after: Optional[str], root: Optional[Path] = None, sizing_rel: Optional[str] = None,
) -> Optional[str]:
    """The engine-ask `Workflow(...)` call that resumes halted run `run_id` in place: `{ask, source,
    resume_run_id, resume_in_place: true[, stop_after]}`, no `sizing`, no `fresh`. The ask is the run's
    recorded text (`relayed-ask.md`, else `ask.md`); `stop_after` is the revise's own or the run's live
    park marker. None when the run records no ask text: the named form cannot be submitted without one.
    A run bound to a sizing with a research block gets `{sizing[, stop_after]}` instead: the submit gate
    refuses the ask form for it. An unreadable sizing keeps the ask form. A run halted before it had a sizing
    gets `{ask, source[, stop_after]}`: a new run, as nothing of it can be resumed."""
    import json

    from coordinator_core.ops.dispatch_emit.ask_contract import (
        ASK_SOURCE_PM, ASK_SOURCE_RELAYED, ASK_TEXT_FILE, RELAYED_ASK_FILE, STOP_AFTER_PLAN, stop_after_plan_live,
    )
    from coordinator_core.warp_fire import SUBMIT_WORKFLOW_NAME

    sized_xs_call = _sized_xs_halt_call(Path(dir_))
    if sized_xs_call is not None:
        return sized_xs_call
    if root is not None and sizing_rel and _sizing_has_research(root, sizing_rel):
        sizing_args: dict = {"sizing": sizing_rel}
        if stop_after == STOP_AFTER_PLAN or stop_after_plan_live(Path(dir_)):
            sizing_args["stop_after"] = STOP_AFTER_PLAN
        return f"Workflow({{name: {json.dumps(SUBMIT_WORKFLOW_NAME)}, args: {json.dumps(sizing_args)}}})"
    for name, source in ((RELAYED_ASK_FILE, ASK_SOURCE_RELAYED), (ASK_TEXT_FILE, ASK_SOURCE_PM)):
        try:
            ask = (Path(dir_) / name).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if ask:
            break
    else:
        return None
    args: dict = {"ask": ask, "source": source}
    if not _halted_unsized(Path(dir_)):
        args.update(resume_run_id=run_id, resume_in_place=True)
    if stop_after == STOP_AFTER_PLAN or stop_after_plan_live(Path(dir_)):
        args["stop_after"] = STOP_AFTER_PLAN
    return f"Workflow({{name: {json.dumps(SUBMIT_WORKFLOW_NAME)}, args: {json.dumps(args)}}})"


def _register_row_ids(root: Path, sizing_rel: Optional[str]) -> list[str]:
    """The sizing register's row ids in register order; `[]` when the register is unreadable."""
    register = rr.read_register(_sizing_plan(root, sizing_rel)[2])
    return [str(r.get(rr.ROW_ID)) for r in register.rows] if register is not None else []


def _unserved_revision_rows(
    root: Path, sizing_rel: Optional[str], unclaimed: Sequence[str],
) -> tuple[Optional[str], list[str]]:
    """`(plan_rel, revise-minted register rows the plan claims but no spine row serves)` through the resume
    gate's own derivation (`ask_gate._unserved_revise_rows`), so the replan scope workflow.revise names and
    the successor's coverage check cannot drift. `(None, [])` when the plan or register is unreadable."""
    from types import SimpleNamespace

    from coordinator_core.ops.dispatch_emit.ask_contract import rulable_ids
    from coordinator_core.ops.dispatch_emit.ask_gate import _unserved_revise_rows

    edge, plan, sizing_text = _sizing_plan(root, sizing_rel)
    register = rr.read_register(sizing_text) if plan is not None else None
    if register is None:
        return None, []
    rows = [r for r in register.rows if isinstance(r, dict)]
    live = set(rulable_ids(rows))
    revised = [
        str(r.get(rr.ROW_ID)) for r in rows
        if _origin(r.get("anchor"))[0] in (ORIGIN_REVISION, ORIGIN_REQUIREMENT) and str(r.get(rr.ROW_ID)) in live
    ]
    return edge, _unserved_revise_rows(revised, {}, unclaimed, SimpleNamespace(plan_rel=edge), root)


def judge_call(dir_: Path, run_id: str, root: Path, sizing_rel: Optional[str]) -> str:
    """The host's submit call that has run `run_id`'s unjudged rows judged: resume in place, else from
    the sizing."""
    from coordinator_core.ops.dispatch_emit.halt_refire import detect_host, host_native_call
    from coordinator_core.warp_fire import fire_command

    named = _named_refire_call(dir_, run_id, None, root, sizing_rel)
    return host_native_call(named or fire_command(sizing_rel), detect_host())


def _owner_lost_replay(root: Path, dir_: Path, run_id: str) -> Optional[dict]:
    """`{next, note}` naming `dispatch.resume_paused` for a `staged_stall` halt whose headless owner died, else None:
    that run's script replays, so no sizing refire is owed."""
    from coordinator_core.ops.dispatch_emit import halt_pauses, halted_run, staged_stall

    marker = halted_run._read(dir_) or {}
    if marker.get("status") != halted_run.STATUS_HALTED or marker.get("halted") != staged_stall.HALT_STAGED_STALL:
        return None
    if halt_pauses._dead_owner_fire(root, run_id) is None:
        return None
    return {
        "next": {"kind": "resume", "call": halt_pauses.resume_command_for(run_id)},
        "note": "run halted, its headless owner died: next.call is a script replay of this run.",
    }


def _refire(
    sizing_rel: Optional[str], root: Optional[Path] = None,
    unclaimed: Optional[tuple[Optional[str], list[str]]] = None, halted: bool = False,
    named: Optional[str] = None,
) -> dict:
    """`{next, note}` for a revision no stage will read: the exact submit call that starts a run which
    will. `halted` words the note for a halted run, whose resume would replay its stages; `named` is that
    run's `_named_refire_call`, which replaces the sizing-only call. When the
    sizing's plan omits register rows, `next.replans` names them: the refire's ledger re-plan leg claims
    them (any arm)."""
    from coordinator_core.ops.dispatch_emit.halt_refire import detect_host, host_native_call
    from coordinator_core.warp_fire import fire_command

    call = host_native_call(named or fire_command(sizing_rel), detect_host())
    plan_rel, missing = unclaimed or (_unclaimed_rows(root, sizing_rel) if root is not None else (None, []))
    unserved_plan, unserved = _unserved_revision_rows(root, sizing_rel, missing) if root is not None else (None, [])
    if unserved:
        plan_rel = plan_rel or unserved_plan
        wanted = {*missing, *unserved}
        missing = [r for r in _register_row_ids(root, sizing_rel) if r in wanted] or [*missing, *unserved]
    if plan_rel:
        state = "run halted" if halted else "run finished"
        rows = ", ".join(missing)
        what = "omits or leaves unserved" if unserved else "omits"
        return {
            "next": {"kind": "refire", "call": call, "replans": {"plan": plan_rel, "rows": missing}},
            "note": (
                f"{state}: {plan_rel} {what} register row(s) {rows}; the refire's ledger re-plan leg adds rows "
                "serving them and claims them before staging, on any arm. Fire next.call."
            ),
        }
    if halted and not sizing_rel:
        return {
            "next": {"kind": "refire", "call": call},
            "note": ("run halted before it had a sizing: nothing of it can be resumed. next.call submits its ask as a new "
                     "run, which does not read this revision; send the revision to the new run."),
        }
    return {
        "next": {"kind": "refire", "call": call},
        "note": (
            "run halted: resumeFromRunId of its stored script replays its stages and never reads this revision; "
            "the refire with next.call carries it into the resumed run."
            if halted else "run finished: nothing reads this revision until a refire."
        ),
    }
