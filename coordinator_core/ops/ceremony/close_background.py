"""
coordinator_core.ops.ceremony.close_background -- JSON-RPC "close.background": pays the run
close legs that cannot fit inside the landing op and records each outcome in the run's
close-job record.

Purpose: the landing op writes the close-job record (``run_close.write_close_job``), launches
this module by ``detached_spawn.spawn_detached`` (``python close_background.py ...``) and returns.
This job pays ``BACKGROUND_LEGS`` in order and rewrites the record through
``run_close.record_leg_outcome``; the reader (``run_close.read_close_job``) turns a leg this job
never recorded into ``failed``. The landing's deferred legs (review-stamp mint, coded stamp, sizing
ship, implemented flip, deliverable cascade, completion entry, baton ship, lessons) write tracked
records; ``close-commit`` appends a plan-completion ledger row for each plan they completed, then
lands exactly the written paths in one commit.

Negative-spec:
  - Runs only the legs the record still lists as ``queued``, and none once its deadline passed.
  - One leg's exception is recorded ``failed`` and the next leg still runs.
  - A leg is not started once the job's cumulative process time reaches ``JOB_BUDGET_MS``; it is
    recorded ``queued`` ("deferred#N"), and ``run_and_continue`` detaches one continuation job for
    it. A leg deferred ``MAX_STALLED_DEFERRALS`` times by jobs that ran nothing is ``failed``.
    ``close-commit`` is exempt, and is re-queued when a leg before it was deferred.
  - No leg globs ``state/sizings`` or scans transcripts: the cascade reads the records the run's own
    plan names (``deliverable_cascade.cascade_run``).
  - The close commit carries only the paths the legs wrote; a peer's dirty file is never staged.
    A lost compare-and-swap re-seeds from the new HEAD up to ``CLOSE_COMMIT_CAS_RETRIES`` times, then
    the leg is ``failed`` naming the still-dirty paths.
  - ``sweep-terminal-sizings`` (638ms cold) is over the job's budget
    (docs/research/2026-10-13-run-close-ws1-headroom-spike.md) and is left out of ``baton-drain``.
  - ``post-close`` runs an index launcher only when ``post_close_admission.admit`` admits it (peak +
    reserve <= kernel-available); a deferral keeps the leg ``ran`` and is named in the detail, and
    each admitted launch posts one Group EM START line. It then runs ``baton-chain-closure``'s ``chain_verdicts``
    for the claimed batons; it is ``failed`` only when a launcher failed or that call raised.
  - The handoff sweep is scoped to the run's claimed batons (``plan_sweep(candidate_ids=...)``).
  - No leg detail carries an absolute or backslashed path; exception text is scrubbed first.
  - Imports are lazy inside each leg; the op module itself stays cheap to load at server start.
"""

from __future__ import annotations

import argparse
import functools
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from coordinator_core.ipc import register_op
from coordinator_core.ops.dispatch_emit import run_close
from coordinator_core.ops.dispatch_emit.run_close import LegResult

GENERATES = []

JOB_BUDGET_MS = 400.0
"""Cumulative process time (this process, not its git children) after which no leg starts."""

BACKGROUND_LEGS: tuple[str, ...] = (
    "review-stamp",
    "coded-stamp",
    "sizing-ship",
    "plan-reconciliation",
    "deliverable-cascade",
    "completion-entry",
    "baton-ship",
    "lessons",
    "close-commit",
    "clean-clone-proof",
    "baton-drain",
    "orientation-refresh",
    "memo-lifecycle",
    "post-close",
    "symbol-knowledge",
    "scratch-reap",
)

_WHOLE_PLAN_LEGS = frozenset({
    "review-stamp", "sizing-ship", "plan-reconciliation", "deliverable-cascade",
    "completion-entry", "baton-ship", "baton-drain", "post-close",
})
_PARTIAL_CLOSE = "partial close: "
_LOG = logging.getLogger(__name__)


def owed_on_reclose(statuses: Mapping[str, str]) -> list[str]:
    """The background legs a re-close re-runs: those ``queued`` or ``failed``, plus a ``not-applicable``
    ``sizing-ship`` when ``plan-reconciliation`` is owed again -- it settles the register that gates it."""
    owed = {leg for leg in BACKGROUND_LEGS if statuses.get(leg) in ("queued", "failed")}
    if "plan-reconciliation" in owed and statuses.get("sizing-ship") == "not-applicable":
        owed.add("sizing-ship")
    if owed & _WHOLE_PLAN_LEGS and "close-commit" in statuses:
        owed.add("close-commit")
    return [leg for leg in BACKGROUND_LEGS if leg in owed]


UNBUDGETED_LEGS: frozenset[str] = frozenset({"close-commit"})
"""Legs the budget guard never stops: they land what the earlier legs already wrote."""

MAX_STALLED_DEFERRALS = 2
"""A leg deferred this many times in a row by jobs that ran nothing is recorded ``failed``."""

_DEFER_TAG = "deferred#"

CLOSE_COMMIT_CAS_RETRIES = 3
"""Re-seeds from the new HEAD after a lost compare-and-swap, before the close commit gives up."""

_HANDOFF_SWEEP_CAP = 150
_SIZINGS_SWEEP_NOTE = "sweep-terminal-sizings not run: 638ms cold, over the 500ms bar"
_CEREMONY_NAME = "run-close"

# close_review imports this name; the scrubber itself lives in run_close.
_scrub = run_close.scrub_detail


@dataclass(frozen=True)
class JobContext:
    """What a leg needs: the main worktree root, the git common dir and the op params."""

    root: Path
    common_dir: Path
    run_id: str
    claimed_batons: tuple[str, ...]
    source_memo: Optional[str]
    terminal_sha: Optional[str] = None
    record: Mapping[str, Any] = field(default_factory=dict)
    written: list = field(default_factory=list)
    trailers: list = field(default_factory=list)
    withheld_wait: str = ""
    coded: dict[str, set[str]] = field(default_factory=dict)
    """``record`` is the parsed close-job record; ``written`` the repo-relative paths the legs wrote
    (what ``close-commit`` lands); ``trailers`` the lines the close commit's message carries."""


Runner = Callable[[JobContext], LegResult]


def _failed(prefix: str, exc: BaseException) -> LegResult:
    return LegResult("failed", run_close.scrub_detail(f"{prefix}{type(exc).__name__}: {exc}"))


def _bin_script(name: str) -> Any:
    """Load ``coordinator/bin/<name>.py`` as a module, with that bin dir's ``lib`` bound."""
    import importlib.machinery
    import importlib.util

    from coordinator_core.bin_lib_binding import exec_module_bin_bound

    bin_dir = Path(__file__).resolve().parents[3] / "coordinator" / "bin"
    module_name = "_close_background_" + name.replace("-", "_")
    loader = importlib.machinery.SourceFileLoader(module_name, str(bin_dir / f"{name}.py"))
    spec = importlib.util.spec_from_file_location(module_name, bin_dir / f"{name}.py", loader=loader)
    if spec is None:
        raise ImportError(f"cannot load {name}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        exec_module_bin_bound(loader, module, str(bin_dir))
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return module


def _baton_drain(ctx: JobContext) -> LegResult:
    """Archive the run's claimed batons that have reached a terminal state."""
    if not ctx.claimed_batons:
        return LegResult("not-applicable", "run claims no baton")
    from coordinator_core.ops.dispatch_emit import process_artifact_policy

    if not process_artifact_policy.hosts_coordinator_state(ctx.root):
        return LegResult("not-applicable", "repo not opted into coordinator state")
    from coordinator_core.ops.fleet._common import archive_and_commit_sync
    from coordinator_core.ops.fleet.archive_terminal_handoffs import plan_sweep

    ids = [Path(b).as_posix() for b in ctx.claimed_batons]
    cascade_note, cascade_failed = _fire_cascade(ctx, ids)
    moves, skipped = plan_sweep(ctx.root, ctx.common_dir, _HANDOFF_SWEEP_CAP, candidate_ids=ids)
    archived = 0
    if moves:
        acted, failed = archive_and_commit_sync(
            worktree_root=ctx.root,
            moves=moves,
            subject=f"fleet: archive {len(moves)} terminal handoff(s)\n\nclose.background for run {ctx.run_id}.",
        )
        archived = len(acted)
        if failed:
            return LegResult(
                "failed",
                run_close.scrub_detail(
                    f"{len(failed)} of {len(moves)} move(s) failed; {cascade_note}; {_SIZINGS_SWEEP_NOTE}"
                ),
            )
    return LegResult(
        "failed" if cascade_failed else "ran",
        run_close.scrub_detail(
            f"archived {archived} of {len(ids)} claimed baton(s), "
            f"{len(skipped)} retained; {cascade_note}; {_SIZINGS_SWEEP_NOTE}"
        ),
    )


def _fire_cascade(ctx: JobContext, ids: Sequence[str]) -> tuple[str, bool]:
    """Fire deliverable.cascade_terminal for the run's terminal batons; returns (detail clause, failed).

    A raise or a commit_error marks the clause failed; the caller still archives. A run whose
    ``deliverable-cascade`` leg already ran skips the corpus op: that leg advanced the run's own records."""
    try:
        paid = (_load_record(ctx.root, ctx.run_id).get("legs") or {}).get("deliverable-cascade")
        if isinstance(paid, dict) and paid.get("status") in ("ran", "discharged"):
            return "cascade: paid by deliverable-cascade", False
    except FileNotFoundError:
        pass
    try:
        from coordinator_core.ops.dispatch_emit.run_baton_cascade import fire_for_batons

        reply = fire_for_batons(ctx.root, ctx.common_dir, ids, ctx.terminal_sha)
    except Exception as exc:  # a cascade failure never strands the archive step
        return f"cascade: failed {type(exc).__name__}", True
    fired = reply.get("fired") or []
    advanced = sum(len(f.get("advanced") or []) for f in fired)
    refused = sum(len(f.get("refused") or []) for f in fired)
    errored = any(f.get("commit_error") for f in fired)
    note = f"cascade: {len(fired)} fired, {advanced} advanced, {refused} refused, {len(reply.get('skipped') or [])} skipped"
    return (f"{note}, commit error" if errored else note), errored


def _orientation_refresh(ctx: JobContext) -> LegResult:
    """Pinboard-only orientation refresh, keeping the pinboard the cache already carries."""
    from coordinator_core.orientation import regenerate_cache as rc

    cache_file = rc.resolve_cache_file(ctx.root)
    rc.patch_pinboard_only(cache_file, rc.read_existing_pinboard(cache_file), repo_root=ctx.root)
    return LegResult("ran", "pinboard-only refresh")


_MEMO_HOLD_DETAIL_CAP = 600


def _memo_hold(ctx: JobContext, inbox: Path, name: str) -> Optional[LegResult]:
    """The outcome that keeps the source memo open, or None when it may be resolved.

    Records this run's covered items on the memo when the plan declares some and items are left.
    """
    def held(status: str, text: str) -> LegResult:
        return LegResult(status, _leg_full(status, text, ctx).detail[:_MEMO_HOLD_DETAIL_CAP])

    plan_rel = _plan_rel(ctx)
    plan_text = _read(ctx, plan_rel) if plan_rel else None
    criterion = _criterion(ctx)
    unfinished = ["unlanded"] if _inputs(ctx).get("unlanded") else []
    if _inputs(ctx).get("incomplete") and (plan_text is None or _incomplete_rows(ctx, plan_rel, plan_text)):
        unfinished.append("incomplete")
    if criterion is not None and criterion.get("status") == "not_met":
        unfinished.append("criterion not_met")
    if unfinished:
        return held("failed", f"source memo {name} left open: run has {', '.join(unfinished)}")

    from coordinator_core.ops.memo import item_coverage

    coverage = None
    if plan_rel:
        if plan_text is None:
            return held("failed", f"source memo {name} left open: plan {plan_rel} is unreadable")
        try:
            coverage = item_coverage.plan_coverage(plan_text)
        except ValueError as exc:
            return held("failed", f"source memo {name} left open: plan {plan_rel} is malformed: {exc}")
    try:
        memo_text = inbox.read_text(encoding="utf-8")
        if coverage is None:
            if item_coverage.needs_declaration(memo_text):
                return held("ran", f"source memo {name} left open: coverage was not declared")
            return None
        if not coverage.covered:
            return held("ran", f"source memo {name} left open: the plan covers no item")
        if not item_coverage.outstanding(memo_text, coverage):
            return None
    except (OSError, ValueError) as exc:
        return held("failed", f"source memo {name} left open: memo is unreadable: {type(exc).__name__}: {exc}")

    recorded = item_coverage.record_coverage(inbox, coverage, ctx.run_id, ctx.terminal_sha or "unrecorded")
    if int(recorded.get("exit_code", 1)) != 0:
        return held("failed", f"source memo {name} left open: coverage not recorded: {recorded.get('error')}")
    left = recorded["outstanding"]
    if not left:
        return None
    return held(
        "ran",
        f"source memo {name} left open: covered {', '.join(coverage.covered)}; outstanding {', '.join(left)}",
    )


def _memo_lifecycle(ctx: JobContext) -> LegResult:
    """Resolve the plan's own source memo from the inbox; already archived is discharged.

    A memo with items outstanding stays in the inbox and no close reply is sent (``_memo_hold``)."""
    if not ctx.source_memo:
        return LegResult("not-applicable", "plan names no source memo")
    from coordinator_core.memo_corpus import memo_corpus_root

    name = Path(ctx.source_memo).name
    corpus = Path(memo_corpus_root(str(ctx.root)))
    inbox = corpus / "inbox" / name
    if not inbox.is_file():
        if (corpus / "archive" / name).is_file():
            return LegResult("discharged", "source memo already archived")
        return LegResult("failed", run_close.scrub_detail(f"source memo {name} is in neither inbox nor archive"))

    hold = _memo_hold(ctx, inbox, name)
    if hold is not None:
        return hold

    from coordinator_core import archive_stamp
    from coordinator_core.ops.ceremony.memo_close_reply import send_close_reply

    reply = send_close_reply(ctx.root, _plan_rel(ctx), ctx.source_memo, ctx.run_id, ctx.terminal_sha)
    if reply is not None and reply.status == "failed":
        return reply
    if ctx.terminal_sha:
        args = (
            "--actioned-note", f"resolved by run {ctx.run_id} at {ctx.terminal_sha}",
            "--realized-by", ctx.terminal_sha,
        )
    else:
        args = ("--actioned-note", f"resolved by run {ctx.run_id}")
    result = archive_stamp.cs_resolve_memo(str(inbox), *args, return_result=True)
    if int(result.get("exit_code", 1)) != 0:
        return LegResult("failed", run_close.scrub_detail(f"resolve refused: {result.get('error', 'exit non-zero')}"))
    note = f"; {reply.detail}" if reply is not None else ""
    return LegResult("ran", run_close.scrub_detail(f"source memo {name} resolved{note}"))


# --------------------------------------------------------------------------------------------
# Deferred landing legs. Each reads the close-job record (``ctx.record``), the plan on disk and
# the terminal commit's object, writes tracked records in place and notes the paths in
# ``ctx.written`` for ``close-commit``. None runs git, globs a corpus or scans a transcript.
# --------------------------------------------------------------------------------------------

_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
_RESOLUTION_SHA = re.compile(r"^[0-9a-f]{7,64}$")
_LANDS_CHUNKS = re.compile(r"^Lands-Chunks:[ \t]*(?P<v>.+?)\s*$", re.M)
_HALTED_WALK_CAP = 500
SIZING_LEDGER_REL = ".coordinator-local/sizings.jsonl"


_NOT_OPTED_IN = "repo not opted into coordinator state"


def _not_opted_in(ctx: JobContext) -> bool:
    """True when the repo has not opted into hosting coordinator state; legs that write state/,
    docs/plans or archive/ return not-applicable (a write would create archive/ and flip the signal)."""
    from coordinator_core.ops.dispatch_emit import process_artifact_policy

    return not process_artifact_policy.hosts_coordinator_state(ctx.root)


def _leg(status: str, text: str, ctx: Optional[JobContext] = None) -> LegResult:
    return LegResult(status, run_close.scrub_detail(text, ctx.root if ctx is not None else None))


def _leg_full(status: str, text: str, ctx: Optional[JobContext] = None) -> LegResult:
    """``_leg`` without the ``DETAIL_CAP`` clip: each whitespace token is scrubbed on its own (a path
    token never spans whitespace), so a refusal's field, value and reason survive whole."""
    root = ctx.root if ctx is not None else None
    cap = run_close.DETAIL_CAP
    tokens = ["".join(run_close.scrub_detail(tok[i:i + cap], root) for i in range(0, len(tok), cap))
              for tok in str(text).split()]
    return LegResult(status, " ".join(tokens))


def _inputs(ctx: JobContext) -> Mapping[str, Any]:
    value = ctx.record.get("inputs")
    return value if isinstance(value, dict) else {}


def _plan_rel(ctx: JobContext) -> Optional[str]:
    value = ctx.record.get("plan_rel")
    return value if isinstance(value, str) and value else None


def _criterion(ctx: JobContext) -> Optional[dict]:
    value = ctx.record.get("criterion")
    return value if isinstance(value, dict) else None


def _note_written(ctx: JobContext, *rels: str) -> None:
    for rel in rels:
        if rel and rel not in ctx.written:
            ctx.written.append(rel)


def _read(ctx: JobContext, rel: str) -> Optional[str]:
    from coordinator_core.ops.dispatch_emit.worktree_snapshot import read_rel

    return read_rel(ctx.root, rel)


def _plan_fm(text: str) -> dict:
    from coordinator_core.frontmatter.primitives import split_frontmatter
    from coordinator_core.ops.dispatch_emit.plan_row_coding import yaml_load

    split = split_frontmatter(text.replace("\r\n", "\n"))
    try:
        fm = (yaml_load(split.fm_text) or {}) if split is not None else {}
    except Exception:  # noqa: BLE001 -- an unparseable frontmatter reads as empty
        return {}
    return fm if isinstance(fm, dict) else {}


def _spine_rows(text: str) -> list:
    from coordinator_core.frontmatter.body_blocks import LocateStatus, locate_fenced_block
    from coordinator_core.ops.dispatch_emit.plan_row_coding import yaml_load

    located = locate_fenced_block(text.replace("\r\n", "\n"))
    if located.status != LocateStatus.LOCATED:
        return []
    try:
        rows = yaml_load(located.body) or []
    except Exception:  # noqa: BLE001
        return []
    return [r for r in rows if isinstance(r, dict) and r.get("id")] if isinstance(rows, list) else []


def _withheld_wait(ctx: JobContext, *, source: Optional[str] = None) -> str:
    """Name the settled criterion's withheld clauses whose owners still owe delivery on this plan."""
    clauses = (_criterion(ctx) or {}).get("withheld_clauses")
    if clauses is None or clauses == []:
        return ""
    from coordinator_core.ops.dispatch_emit.spine_read import (
        AmbiguousExternalGateError, _frontmatter_external_gates, drop_em_discharged, with_canonical_disposition,
    )

    clauses = clauses if isinstance(clauses, list) else [clauses]
    plan = _plan_rel(ctx)
    if source is None:
        source = (_read(ctx, plan) or "") if plan else ""
    rows = {r["id"]: with_canonical_disposition(r) for r in _spine_rows(source) if isinstance(r["id"], str)}
    owners = _owner_ids(clauses)
    delivered = {rid for rid in owners & rows.keys() if rows[rid].get("disposition") in ("coded", "delivered_elsewhere")}
    open_ids = [rid for rid in sorted(owners & rows.keys()) if rows[rid].get("disposition") == "open"]
    try:
        gates = _frontmatter_external_gates(source, set(rows))
        if plan and open_ids:
            remaining = drop_em_discharged(ctx.root / plan, source, list(rows.values()), open_ids)
            delivered.update(set(open_ids) - set(remaining))
    except AmbiguousExternalGateError:
        gates = {}
    sibling_waits = _sibling_wait_notes(_inputs(ctx).get("sibling_blocked"))

    def dependency(rid: Any) -> str:
        if not isinstance(rid, str) or rid not in rows:
            return f"unresolved owner {rid}"
        row = rows[rid]
        inline = row.get("external_gate")
        fields = [
            " ".join(str(g[key]) for key in ("owner_repo", "requires", "closure_key") if g.get(key))
            for g in [*(inline if isinstance(inline, list) else []), *gates.get(rid, ())]
            if isinstance(g, dict) and g.get("cleared") is not True
        ]
        wait = ", ".join(filter(None, fields)) or ("needs_slot" if row.get("needs_slot") is True else "delivery")
        return f"{rid} ({wait}){sibling_waits.get(rid, '')}"

    waiting = []
    for clause in clauses:
        ids = clause.get("rows") if isinstance(clause, dict) else None
        pending = [dependency(rid) for rid in ids if not isinstance(rid, str) or rid not in delivered] if isinstance(ids, list) else []
        if not ids or not isinstance(ids, list):
            pending = ["unresolved owner"]
        if pending:
            label = (clause.get("id") or clause.get("clause") or clause) if isinstance(clause, dict) else clause
            waiting.append(f"{label} waits for {', '.join(pending)}")
    return _PARTIAL_CLOSE + "; ".join(waiting) if waiting else ""


def _withheld_register_ids(criterion: Mapping[str, Any]) -> set[str]:
    clauses = criterion.get("withheld_clauses")
    return {
        rid for clause in (clauses if isinstance(clauses, list) else [])
        if isinstance(clause, dict) and isinstance(clause.get("register_rows"), list)
        for rid in clause["register_rows"] if isinstance(rid, str)
    }


def _open_ids(rows: Sequence[dict]) -> set:
    from coordinator_core.execute_plan_assemble.row_spans import _row_disposition

    return {str(r["id"]) for r in rows if _row_disposition(r) == "open"}


def _meta(ctx: JobContext, sha: Optional[str]) -> Optional[dict]:
    from coordinator_core.git.commit_walk import commit_meta

    return commit_meta(ctx.common_dir, sha) if sha else None


def _withheld_declared(ctx: JobContext, sha: Optional[str], paths: Any) -> bool:
    """True when the commit's ``Checkpoint-Withheld:`` trailer names any of ``paths``: no credit for it."""
    return bool(_withheld_of(str(ctx.common_dir), sha).intersection(paths))


@functools.lru_cache(maxsize=256)
def _withheld_of(common_dir: str, sha: Optional[str]) -> frozenset:
    """The paths a commit's trailer withholds; a sha is immutable, so read once per commit."""
    from coordinator_core.git.commit_walk import commit_meta
    from coordinator_core.ops.dispatch_emit.checkpoint_stamp import checkpoint_withheld

    meta = commit_meta(common_dir, sha) if sha else None
    return frozenset(checkpoint_withheld((meta or {}).get("message") or ""))


def _blob(ctx: JobContext, sha: Optional[str], rel: str) -> Any:
    from coordinator_core.git.rollback_check import _blob_at_commit

    return _blob_at_commit(ctx.common_dir, sha, rel) if sha else None


def _lands_chunk_ids(message: str) -> list:
    return sorted({
        i for m in _LANDS_CHUNKS.finditer(message) for i in re.split(r"[,\s]+", m.group("v")) if i
    })


def _close_kind(text: str) -> tuple:
    """``(close kind, plan_governs)`` off the plan frontmatter, as ``run_close.CLOSE_KINDS`` names them;
    the landing op's own classifier, so the two cannot disagree."""
    from coordinator_core.ops.dispatch_emit.land_run import _close_kind as landing_close_kind

    return landing_close_kind(text)


def _queue_review(ctx: JobContext, receipt_rel: str) -> None:
    """Point the record at the stamped file and queue the ``review`` leg ``post-close`` launches."""
    try:
        record = _load_record(ctx.root, ctx.run_id)
        if "review" in (record.get("legs") or {}):
            return
        deadline = datetime.fromisoformat(str(record.get("deadline", "")))
        run_close.amend_close_job(
            ctx.root, ctx.run_id, review_receipt=receipt_rel, queue=("review",), deadline=deadline
        )
    except Exception:  # noqa: BLE001 -- the stamp stands; the review leg then reads absent
        pass


_TRACKED_RECEIPT_DIR = "state/review-receipts"


def _is_ignored(ctx: JobContext, rel: str) -> bool:
    from coordinator_core.ops.ceremony import git_native

    got = git_native.check_ignore(ctx.root, [rel])
    return got.returncode == 0 and bool(got.stdout.strip())


def _tracked_receipt(ctx: JobContext, record_rel: str) -> str:
    """The minted inventory record's rel when git can carry it, else its copy under
    ``state/review-receipts/`` -- a clone drops an ignored record, and the review leg reads the receipt."""
    try:
        if not _is_ignored(ctx, record_rel):
            return record_rel
        run_dir, _, name = record_rel.rpartition("/")
        mirror_rel = f"{_TRACKED_RECEIPT_DIR}/{run_dir.rsplit('/', 1)[-1]}-{name}"
        if _is_ignored(ctx, mirror_rel):
            return record_rel
        target = ctx.root / mirror_rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((ctx.root / record_rel).read_bytes())
    except Exception:  # noqa: BLE001 -- the stamp stands on the record; only its durability is lost
        return record_rel
    return mirror_rel


def _review_stamp(ctx: JobContext) -> LegResult:
    """Mint the plan's ``review_stamp`` (a mise run: the receipt on its inventory record) against the
    terminal commit. A refusal is the leg's ``failed`` detail; the landed commit stands."""
    plan_rel, sha = _plan_rel(ctx), ctx.terminal_sha
    if not plan_rel:
        return run_close.review_skipped("no-plan", root=ctx.root)
    if not sha:
        return run_close.review_skipped("no-terminal-commit", root=ctx.root)
    if _not_opted_in(ctx):
        return run_close.review_skipped("not-opted-in", _NOT_OPTED_IN, ctx.root)
    from coordinator_core.ops import review_stamp as rs
    from coordinator_core.ops._path_guard import contained_path
    from coordinator_core.ops.dispatch_emit import plan_row_coding
    from coordinator_core.ops.dispatch_emit.ask_contract import SPINE_SUFFIX

    if contained_path(ctx.root / plan_rel, [ctx.root]) is None:
        return run_close.review_unminted("plan path escapes the worktree", ctx.root)
    resolved = None
    record_rel = _inputs(ctx).get("review_record")
    if isinstance(record_rel, str) and record_rel:
        data = rs._load_sidecar(ctx.root / record_rel)
        if data is None:
            return run_close.review_unminted(f"review record {record_rel} is unreadable", ctx.root)
        resolved = (sha, ctx.root / record_rel, data)
    try:
        if plan_rel.endswith(SPINE_SUFFIX):
            found = plan_row_coding.inventory_record_rel(ctx.root, plan_rel)
            if found is None:
                return run_close.review_skipped("no-inventory-record", root=ctx.root)
            rs.mint_receipt(ctx.root / found[0], ctx.root, resolved=resolved)
            stamped = _tracked_receipt(ctx, found[0])
        else:
            rs.mint(
                ctx.root / plan_rel, ctx.root, build_test_path=None, resolved=resolved, criterion_open_ok=True
            )
            stamped = plan_rel
    except rs.MintRefusal as exc:
        return run_close.review_unminted(str(exc), ctx.root)
    _note_written(ctx, stamped)
    _queue_review(ctx, stamped)
    return _leg("ran", f"review stamp minted on {stamped}", ctx)


def _checkpoint_rows_from(ctx: JobContext, plan_rel: str, text: str, start: Any, exclude: frozenset) -> dict:
    """``{checkpoint sha: {plan: {row id}}}`` of still-open rows same-plan checkpoints landed, walking
    first parents in-process from *start*."""
    if not isinstance(start, str) or not _FULL_SHA.fullmatch(start):
        return {}
    wanted = frozenset(_open_ids(_spine_rows(text)) - set(exclude))
    if not wanted:
        return {}
    from coordinator_core.ops.dispatch_emit import plan_row_coding
    from coordinator_core.ops.dispatch_emit.checkpoint_stamp import checkpoint_rows_landed, plan_created_floor

    walk = checkpoint_rows_landed(
        ctx.root, plan_rel, start, wanted, floor_epoch=plan_created_floor(text), cap=_HALTED_WALK_CAP
    )
    landed: dict = {}
    for csha, ids in walk.landed.items():
        by_plan = plan_row_coding.source_rows_by_plan(ctx.root, plan_rel, sorted(ids))
        if by_plan:
            landed[csha] = by_plan
    return landed


def _checkpoint_of(ctx: JobContext, plan_rel: str, sha: str, chunks: list) -> dict:
    """Chunk id -> sha of the run's own ``checkpoint(wave N)`` commit that landed its writes, walking
    first parents from the terminal commit's parent while the subject is a checkpoint of this plan."""
    from coordinator_core.ops.dispatch_emit.checkpoint_stamp import (
        CHECKPOINT_PLAN_LINE,
        CHECKPOINT_SUBJECT,
        checkpoint_withheld,
        is_stamp_commit,
    )

    parents = (_meta(ctx, sha) or {}).get("parents") or []
    cur = parents[0] if parents else None
    checkpoints: list = []  # newest first: (sha, parent, named ids, withheld paths)
    for _ in range(_HALTED_WALK_CAP):
        meta = _meta(ctx, cur)
        if meta is None:
            break
        message = meta.get("message") or ""
        if is_stamp_commit(message) and meta.get("parents"):
            cur = meta["parents"][0]
            continue
        subject = CHECKPOINT_SUBJECT.match((message.splitlines() or [""])[0].strip())
        plan = CHECKPOINT_PLAN_LINE.search(message)
        if not subject or not meta.get("parents") or not plan or plan.group("v") != plan_rel:
            break
        named = {i.strip() for i in subject.group("ids").split(",") if i.strip()}
        checkpoints.append((cur, meta["parents"][0], named, checkpoint_withheld(message)))
        cur = meta["parents"][0]
    out: dict = {}
    for chunk in chunks:
        hits = [
            (csha, named) for csha, parent, named, withheld in reversed(checkpoints)
            if not withheld.intersection(chunk.paths) and any(_blob(ctx, csha, p) != _blob(ctx, parent, p) for p in chunk.paths)
        ]
        if hits:
            out[chunk.id] = next((h[0] for h in hits if chunk.id in h[1]), hits[0][0])
    return out


def _review_only_hits(ctx: JobContext, sha: str, review_only: Mapping[str, Any], open_ids: set) -> tuple:
    """``({row id: sha}, [row ids with no delta])`` for a review-only run: the newest commit in
    ``run_base..sha`` changing a blob in the row's writes closes it."""
    base = review_only.get("run_base")
    wanted = {str(i) for i in review_only.get("open_rows") or []} & open_ids
    rows = [r for r in review_only.get("rows") or [] if isinstance(r, dict) and str(r.get("id")) in wanted]
    if not isinstance(base, str) or not base or not rows:
        return {}, []
    delta: list = []  # newest first: (sha, parent)
    cur, reached = sha, False
    for _ in range(_HALTED_WALK_CAP):
        if cur.startswith(base):
            reached = True
            break
        meta = _meta(ctx, cur)
        if meta is None or not meta.get("parents"):
            break
        delta.append((cur, meta["parents"][0]))
        cur = meta["parents"][0]
    if not reached:
        delta = []
    hits: dict = {}
    no_delta: list = []
    for row in rows:
        paths = [p for p in row.get("paths") or [] if isinstance(p, str)]
        hit = next((c for c, parent in delta if not _withheld_declared(ctx, c, paths) and any(_blob(ctx, c, p) != _blob(ctx, parent, p) for p in paths)), None)
        if hit is None:
            no_delta.append(str(row["id"]))
        else:
            hits[str(row["id"])] = hit
    return hits, no_delta


def _landed_row_shas(ctx: JobContext, shas: Sequence[str], rows: Mapping[str, dict], skip: set) -> dict:
    """``{open row id: sha}`` for each open row declaring ``writes`` (no ``writes_under``) that the accepted
    record's *shas* together changed in full, against each one's first parent; the sha is the first of *shas*
    to change one of them. A path a sha's ``Checkpoint-Withheld:`` trailer names is not changed by it."""
    changed: dict = {}  # sha -> {path: changed}

    def _changed(sha: str, path: str) -> bool:
        if path not in changed.setdefault(sha, {}):
            parents = (_meta(ctx, sha) or {}).get("parents") or []
            changed[sha][path] = (
                not _withheld_declared(ctx, sha, [path])
                and _blob(ctx, sha, path) != _blob(ctx, parents[0] if parents else None, path)
            )
        return changed[sha][path]

    out: dict = {}
    for rid in _open_ids(list(rows.values())) - skip:
        paths = [w for w in (rows[rid].get("writes") or []) if isinstance(w, str) and w]
        if not paths or rows[rid].get("writes_under"):
            continue
        carriers = [next((s for s in shas if _changed(s, p)), None) for p in paths]
        if all(carriers):
            out[rid] = carriers[0]
    return out


def _finished_row_shas(
    ctx: JobContext, shas: Sequence[str], plan_text: str, rows: Mapping[str, dict], skip: set
) -> dict:
    """``{open row id: (sha, detail or None)}`` for each row ``landed_run_rows.finished_rows`` credits to
    this run's recorded landing: the first of *shas* that changed one of its paths, or the terminal commit
    with a no-op detail for a row that declares no writes."""
    from coordinator_core.ops.dispatch_emit import plan_row_coding as prc
    from coordinator_core.ops.dispatch_emit.halted_run_landed import _changed_by_sha
    from coordinator_core.ops.dispatch_emit.landed_run_rows import finished_rows

    changed = _changed_by_sha(ctx.root, list(shas))
    ordered = [*(s for s in shas if s != ctx.terminal_sha), ctx.terminal_sha]
    done = finished_rows(
        ctx.root, run_close.bare_run_id(ctx.run_id), plan_text, set().union(*changed.values()), ordered
    )

    def _norm(value: Any) -> list:
        return [str(p).replace("\\", "/").rstrip("/").casefold() for p in ([value] if isinstance(value, str) else value or [])]

    out: dict = {}
    for rid, kind in done.items():
        if rid in skip:
            continue
        if kind == "noop":
            out[rid] = (ctx.terminal_sha, prc.NOOP_DETAIL)
            continue
        files, dirs = set(_norm(rows[rid].get("writes"))), tuple(d + "/" for d in _norm(rows[rid].get("writes_under")))
        for s in shas:
            if any(p in files or p.startswith(dirs) for p in changed[s]):
                out[rid] = (s, None)
                break
    return out


def _land_if_withheld(text: str, root: "Optional[Path]" = None) -> str:
    """``landed_run_rows.land_if_rows_closed``: ``text`` advanced to ``landed`` when no open row is left to code."""
    from coordinator_core.ops.dispatch_emit.landed_run_rows import land_if_rows_closed

    return land_if_rows_closed(text, root)


def _coded_stamp(ctx: JobContext) -> LegResult:
    """Stamp the run's credited rows ``coded`` in the plan, each against the commit that landed it: the
    terminal commit, the run's own checkpoint, an outside landing, or (no change) the terminal commit with
    a no-op detail. Rows an earlier fire, a halt commit or a review-only run landed close at that commit."""
    plan_rel, sha = _plan_rel(ctx), ctx.terminal_sha
    if not plan_rel or not sha:
        return _leg("not-applicable", "run has no plan or terminal commit")
    from coordinator_core.ops.dispatch_emit import process_artifact_policy

    if not process_artifact_policy.hosts_coordinator_state(ctx.root):
        return _leg("not-applicable", "repo not opted into coordinator state")
    text = _read(ctx, plan_rel)
    if text is None:
        return _leg("failed", f"plan {plan_rel} is unreadable", ctx)
    from types import SimpleNamespace

    from coordinator_core.ops.dispatch_emit import plan_row_coding as prc

    inputs = _inputs(ctx)
    rows = {str(r["id"]): r for r in _spine_rows(text)}
    given = inputs.get("credited_rows")
    credited = [str(i) for i in given] if isinstance(given, list) else _lands_chunk_ids((_meta(ctx, sha) or {}).get("message") or "")
    parents = (_meta(ctx, sha) or {}).get("parents") or []
    parent = parents[0] if parents else None
    landed = [s for s in inputs.get("landed_shas") or () if isinstance(s, str) and _FULL_SHA.fullmatch(s)]
    from_record = _landed_row_shas(ctx, landed, rows, set(credited)) if landed else {}

    groups: dict = {}  # (sha, detail or None) -> {run-plan row id}
    for rid, rsha in from_record.items():
        groups.setdefault((rsha, None), set()).add(rid)
    if landed:
        for rid, key in _finished_row_shas(ctx, landed, text, rows, set(credited) | set(from_record)).items():
            groups.setdefault(key, set()).add(rid)
    undecided: list = []
    for cid in credited:
        paths = [w for w in (rows.get(cid, {}).get("writes") or []) if isinstance(w, str) and w]
        if not paths:
            groups.setdefault((sha, prc.NOOP_DETAIL), set()).add(cid)
        elif not _withheld_declared(ctx, sha, paths) and any(_blob(ctx, sha, p) != _blob(ctx, parent, p) for p in paths):
            groups.setdefault((sha, None), set()).add(cid)
        else:
            undecided.append(SimpleNamespace(id=cid, paths=paths))
    attributed = _checkpoint_of(ctx, plan_rel, sha, undecided) if undecided else {}
    for cid, csha in attributed.items():
        groups.setdefault((csha, None), set()).add(cid)
    rest = [c for c in undecided if c.id not in attributed]
    outside = prc.outside_landings(ctx.root, sha, plan_rel, rest) if rest else {}
    for cid, shas in outside.items():
        groups.setdefault((shas[0], prc.outside_landing_detail(shas)), set()).add(cid)
    for c in rest:
        if c.id not in outside:
            groups.setdefault((sha, prc.NOOP_DETAIL), set()).add(c.id)

    no_delta: list = []
    review_only = inputs.get("review_only")
    criterion = _criterion(ctx)
    if isinstance(review_only, dict) and not (criterion or {}).get("status") == "not_met":
        hits, no_delta = _review_only_hits(ctx, sha, review_only, _open_ids(list(rows.values())))
        for rid, csha in hits.items():
            groups.setdefault((csha, None), set()).add(rid)

    coding: dict = {}  # plan -> [(sha, ids, details)]
    own = {i for ids in groups.values() for i in ids}
    for (csha, detail), ids in groups.items():
        for plan, mapped in prc.source_rows_by_plan(ctx.root, plan_rel, sorted(ids)).items():
            coding.setdefault(plan, []).append((csha, set(mapped), {r: detail for r in mapped} if detail else {}))
    resume = inputs.get("resume_halt_sha")
    predecessor: dict = {}
    if isinstance(resume, str) and _FULL_SHA.fullmatch(resume):
        halt_ids = _lands_chunk_ids((_meta(ctx, resume) or {}).get("message") or "")
        predecessor = prc.source_rows_by_plan(ctx.root, plan_rel, halt_ids) if halt_ids else {}
        for plan, ids in predecessor.items():
            coding.setdefault(plan, []).append((resume, set(ids), {}))
    earlier = _checkpoint_rows_from(
        ctx, plan_rel, text, resume if isinstance(resume, str) else (parents[0] if parents else None), frozenset(own)
    )
    for csha, by_plan in earlier.items():
        for plan, ids in by_plan.items():
            fresh = set(ids) - set(predecessor.get(plan, ()))
            if fresh:
                coding.setdefault(plan, []).append((csha, fresh, {}))

    from coordinator_core.frontmatter.schema_validate import check_plan_tasks_source
    from coordinator_core.ops.spine_dump import SpineWriteRefused
    from coordinator_core.session.claimed_write import replace_text

    coded = 0
    # The run's own plan gets the status step even with no row to flip: the landing may have coded them already.
    coding.setdefault(plan_rel, [])
    for plan, steps in sorted(coding.items()):
        original = _read(ctx, plan)
        if original is None:
            continue
        updated, flipped_all = original, set()
        try:
            for csha, ids, details in steps:
                updated, flipped = prc.flip_rows_coded(updated, set(ids) - flipped_all, csha, details)
                flipped_all.update(flipped)
        except SpineWriteRefused as exc:
            return _leg("failed", f"{plan}: stamped spine refused: {exc}", ctx)
        if not flipped_all and plan != plan_rel:
            continue
        if plan != plan_rel or not ctx.withheld_wait:
            updated = _land_if_withheld(updated, ctx.root)
        if updated == original:
            continue
        invalid = check_plan_tasks_source(updated)
        if invalid is not None and check_plan_tasks_source(original) is None:
            return _leg("failed", f"{plan}: stamped spine fails schema: {invalid}", ctx)
        replace_text(ctx.root / plan, updated)
        _note_written(ctx, plan)
        ctx.coded[plan] = flipped_all
        coded += len(flipped_all)
    detail = f"{coded} row(s) coded ({sha[:7]})"
    if no_delta:
        detail += f"; review-only rows with no delta left open: {', '.join(no_delta)}"
    return _leg("ran", detail, ctx)


def _unsent_memos(ctx: JobContext, text: str) -> list:
    """``row id (slug)`` of the plan's open memo-send rows whose sender-side receipt is absent."""
    from coordinator_core.ops.dispatch_emit.memo_rows import _is_memo_send_row, memo_receipt_exists, memo_row_slug

    out: list = []
    for row in _spine_rows(text):
        if row.get("performer") == "em" or (row.get("disposition") or "open") != "open" or not _is_memo_send_row(row):
            continue
        slug = memo_row_slug(row)
        if slug is None or not memo_receipt_exists(ctx.root, slug):
            out.append(f"{row['id']} ({slug or 'no slug'})")
    return out


def _sibling_wait_notes(entries: Any) -> dict[str, str]:
    """Row id -> ``" (waits on sibling run <id>, <status>; after it lands: <refire>)"`` from the close
    input ``sibling_blocked``; first entry per row wins, malformed entries are skipped."""
    notes: dict[str, str] = {}
    if not isinstance(entries, list):
        return notes
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("row") or not entry.get("run_id"):
            continue
        notes.setdefault(
            str(entry["row"]),
            f" (waits on sibling run {entry['run_id']}, {entry.get('status')}; after it lands: {entry.get('refire')})",
        )
    return notes


def _incomplete_rows(ctx: JobContext, plan_rel: str, text: str) -> list[str]:
    """The record's incomplete rows the plan has not since closed or the EM discharged: landing a row
    late never clears it from the record."""
    from coordinator_core.ops.dispatch_emit.spine_read import NON_DISPATCHABLE_DISPOSITIONS, drop_em_discharged

    recorded = [str(c) for c in (_inputs(ctx).get("incomplete") or ())]
    if not recorded:
        return []
    rows = _spine_rows(text)
    resolved = {
        str(r.get("id")) for r in rows if (r.get("disposition") or "open") in NON_DISPATCHABLE_DISPOSITIONS
    }
    remaining = [c for c in recorded if c not in resolved]
    return list(drop_em_discharged(ctx.root / plan_rel, text, rows, remaining)) if remaining else []


def _close_engine_run(record: Mapping[str, Any]) -> Optional[dict]:
    """Only jobs queued before the falsifier mark may rely on the judge alone."""
    from coordinator_core.ops.dispatch_emit.completion_gate import recorded_engine_run

    engine = recorded_engine_run(record)
    if engine is None and record.get(run_close.ENGINE_RUN_EXPECTED_KEY) is not True:
        return {"status": "not_applicable", "reason": "the close was queued before landings recorded a falsifier result"}
    return engine


def _plan_flip(ctx: JobContext) -> LegResult:
    """Write the plan's ``implemented`` status (uncommitted; ``close-commit`` lands it) once its minted
    review stamp records a met criterion, no cascade (the ``deliverable-cascade`` leg owns it)."""
    plan_rel, sha = _plan_rel(ctx), ctx.terminal_sha
    if not plan_rel or not sha:
        return _leg("not-applicable", "run has no plan or terminal commit")
    from coordinator_core.ops.dispatch_emit import process_artifact_policy

    if not process_artifact_policy.hosts_coordinator_state(ctx.root):
        return _leg("not-applicable", "repo not opted into coordinator state")
    text = _read(ctx, plan_rel)
    if text is None:
        return _leg("failed", f"plan {plan_rel} is unreadable", ctx)
    kind, governs = _close_kind(text)
    preset = run_close.kind_presets(kind, plan_governs=governs).get("plan-reconciliation")
    if preset is not None:
        return preset
    tells = ctx.record.get("falsifier_broken")
    if isinstance(tells, list):
        return _leg(
            "failed",
            "falsifier integrity BROKEN at pre-dispatch (" + (", ".join(tells) or "no tell named")
            + "): not self-stamped; close through the EM re-judge route",
            ctx,
        )
    inputs = _inputs(ctx)
    remaining = _incomplete_rows(ctx, plan_rel, text)
    if remaining:
        return _leg("failed", f"incomplete chunks remain: {sorted(remaining)}", ctx)
    fm = _plan_fm(text)
    stamp = fm.get("review_stamp")
    if not isinstance(stamp, dict):
        return _leg("failed", "no review stamp minted")
    unsent = _unsent_memos(ctx, text)
    if unsent:
        return _leg("failed", "memo not sent (no sender-side receipt): " + ", ".join(unsent), ctx)
    import copy

    from coordinator_core.ops.dispatch_emit import register_gate

    judged = _criterion(ctx)
    if judged is not None:
        settled = copy.deepcopy(judged)
        if withheld_ids := _withheld_register_ids(settled):
            # The live register can now prove rows the historical judge carried open.
            settled["register_rows"] = [
                r for r in (settled.get("register_rows") or ())
                if isinstance(r, dict) and (r.get("id") not in withheld_ids or r.get("status") == "met")
            ]
        reason = register_gate.register_gate(
            ctx.root, plan_rel, {"criterion": settled}, tuple(inputs.get("ledger_judged") or ()),
            run_id=ctx.run_id,
        )
        if reason:
            return _leg("failed", reason, ctx)
    from coordinator_core.archive_stamp import _open_spine_row_ids

    open_rows = _open_spine_row_ids(ctx.root / plan_rel)
    if open_rows:
        waits = _sibling_wait_notes(inputs.get("sibling_blocked"))
        shown = [f"{row}{waits[row]}" if row in waits else row for row in open_rows]
        return _leg("failed", f"{len(open_rows)} spine row(s) still open: {', '.join(shown)}", ctx)
    criterion = stamp.get("criterion") if isinstance(stamp.get("criterion"), dict) else {}
    status = criterion.get("status")
    ledger_met = inputs.get("ledger_met") if isinstance(inputs.get("ledger_met"), str) else None
    if status == "met":
        observation = str(criterion.get("observation") or "").strip()
        source = criterion.get("sidecar") or "the run's criterion leg"
    elif status == "indeterminate" or (judged or {}).get("status") == "indeterminate":
        return _leg("failed", f"criterion indeterminate. {run_close.rejudge_instruction(plan_rel)}", ctx)
    elif run_close.ledger_discharges(status, ledger_met):
        observation, source = ledger_met.strip(), "requirements ledger"
    else:
        return _leg("failed", "review_stamp criterion is not met")
    if not observation:
        return _leg("failed", "criterion observation is empty")
    from coordinator_core.ops import plan_status_transition
    from coordinator_core.ops.dispatch_emit.completion_gate import engine_run_blocker

    engine = _close_engine_run(ctx.record)
    unrun = engine_run_blocker(engine)
    if unrun:
        return _leg("failed", f"{unrun}; send the run's landing op again to record its result", ctx)
    if engine["status"] not in ("pass", "not_possible", "not_applicable"):
        reason = str(engine.get("reason") or f"engine falsifier {engine['status']}")
        return _leg("failed", f"{reason}; {engine['next']}" if engine.get("next") else reason, ctx)
    # A pass that came from a command holds only while what it judged is unchanged.
    if engine["status"] == "pass" and ("how" in engine or "blobs" in engine):
        from coordinator_core.ops.dispatch_emit import falsifier_job

        paths = falsifier_job.declared_paths(ctx.root, run_close.bare_run_id(ctx.run_id), plan_rel)
        stale = falsifier_job.stale_reason(ctx.root, engine, engine.get("how"), paths)
        if stale:
            return _leg(
                "failed",
                f"{stale}; call dispatch.terminal_commit with {{plan_path, run_id}} to run the falsifier again",
                ctx,
            )

    import contextlib
    import io

    why = (judged or {}).get("reason")
    recorded = fm.get("exit_criterion_met") is not None
    err = io.StringIO()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
        rc = plan_status_transition.stamp_implemented(
            str(ctx.root / plan_rel),
            **(
                {}
                if recorded
                else {
                    "falsifier_verdict": "pass",
                    "falsifier_output": observation[: plan_status_transition._FALSIFIER_OUTPUT_MAX],
                    "prose": f"criterion met at {sha} per {source}"
                    + (f"; {why.strip()}" if isinstance(why, str) and why.strip() else ""),
                }
            ),
            no_commit=True,
            ship_sha=sha,
            ledger_met=ledger_met if status != "met" else None,
            cascade=False,
        )
    if rc != 0:
        refused = err.getvalue().strip()
        if _WIRING_REFUSAL in refused or _REGISTER_REFUSAL in refused:
            return _land_plan_after_refusal(ctx, plan_rel, sha, refused)
        return _leg("failed", refused, ctx)
    _note_written(ctx, plan_rel)
    deferred = [] if kind == "xs-s-run" else sorted(
        str(r["id"]) for r in _spine_rows(_read(ctx, plan_rel) or "") if r.get("deferred") is True
    )
    if deferred:
        return _leg("failed", "deferred rows unharvested: " + ", ".join(deferred), ctx)
    folded = _fold_observations(ctx, plan_rel)
    if folded.startswith("failed: "):
        return _leg("failed", "plan implemented; fold-execution-observations " + folded, ctx)
    return _leg("ran", f"plan implemented; {folded}")


_WIRING_REFUSAL = "wiring: "
_REGISTER_REFUSAL = "register: "


def _land_plan_after_refusal(ctx: JobContext, plan_rel: str, sha: str, refused: str) -> LegResult:
    """Every row is closed and the criterion met, but ``stamp-implemented`` refused on the plan's wiring or register declaration: write ``landed`` (the status a ``depends_on_plan`` ``status: landed`` edge reads) and keep the leg ``failed`` naming the refusal, so the unwired parts still surface.

    trap: ``stamp-landed`` is otherwise EM-typed; this is its one engine caller, reached only after every spine row closed.
    """
    import contextlib
    import io

    from coordinator_core.ops import plan_status_transition

    err = io.StringIO()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
        rc = plan_status_transition.main([
            "stamp-landed", "--plan", str(ctx.root / plan_rel), "--no-commit",
            "--reason", f"landed at {sha[:10]}: every spine row closed; implemented refused: {refused[:400]}",
        ])
    if rc != 0:
        return _leg_full("failed", f"stamp-landed refused: {err.getvalue().strip()}; {refused}", ctx)
    _note_written(ctx, plan_rel)
    return _leg_full("failed", f"plan stamped landed, not implemented: {refused}", ctx)


_FOLD_HARD_SKIPS = frozenset(
    {"plan-not-found", "slug-derivation-failed", "invalid-slug", "repo-root-unresolvable"}
)


def _fold_observations(ctx: JobContext, plan_rel: str) -> str:
    """Run ``ops/fold_execution_record`` on the plan in process (the ``d-fold-execution-observations``
    directive's runner). Returns ``"folded N chunk observation(s)"``, ``"fold skipped: <why>"`` (a fold
    with nothing to fold is not a failure) or ``"failed: <error>"``. The fold never edits the plan; this
    leg writes its Part A (``## Execution Observations``) into the plan, replacing an existing section."""
    import contextlib
    import io

    from coordinator_core.ops import fold_execution_record

    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = fold_execution_record.main(["--plan", str(ctx.root / plan_rel)])
    except Exception as exc:  # noqa: BLE001 -- a raising fold fails this leg by name
        return f"failed: {type(exc).__name__}: {exc}"
    if rc != 0:
        return f"failed: exit {rc}: {err.getvalue().strip()}"
    text = out.getvalue()
    marker = "<!-- coordinator-fold-execution-record: SKIP"
    if marker in text:
        why = text.split(marker, 1)[1].split("-->", 1)[0].strip().split(" ", 1)[0]
        why = why or "no observations"
        if why in _FOLD_HARD_SKIPS:
            return f"failed: {why}"
        return f"fold skipped: {why}"
    part_a = text.split("## Completion Entry Prose", 1)[0].strip()
    try:
        _write_observations(ctx, plan_rel, part_a)
    except Exception as exc:  # noqa: BLE001 -- an unwritable plan fails this leg by name
        return f"failed: observations not written: {type(exc).__name__}: {exc}"
    _note_written(ctx, plan_rel)
    return f"folded {text.count('### ')} chunk observation(s)"


_OBS_HEADING = re.compile(r"^## Execution Observations[ \t]*$", re.MULTILINE)
_H2 = re.compile(r"^## ", re.MULTILINE)


def _write_observations(ctx: JobContext, plan_rel: str, section: str) -> None:
    """Put ``section`` in the plan as its one ``## Execution Observations`` block: replace the existing
    block (up to the next ``## `` heading) or append at the end. Keeps the plan's newline style."""
    from coordinator_core.session.claimed_write import replace_text

    path = ctx.root / plan_rel
    raw = path.read_bytes().decode("utf-8")
    newline = "\r\n" if "\r\n" in raw else "\n"
    body = raw.replace("\r\n", "\n")
    # Trap: the block ends at the next `## ` heading, so an inner `## ` from the sidecar would leave
    # an orphan tail on the next close; demote inner level-2 headings to keep one block.
    head, _, rest = section.replace("\r\n", "\n").partition("\n")
    if rest:
        section = head + "\n" + "\n".join("#" + ln if ln.startswith("## ") else ln for ln in rest.split("\n"))
    found = _OBS_HEADING.search(body)
    if found is None:
        updated = body.rstrip("\n") + "\n\n" + section + "\n"
    else:
        nxt = _H2.search(body, found.end())
        tail = "\n" + body[nxt.start():] if nxt else ""
        updated = body[: found.start()] + section + "\n" + tail
    if updated != body:
        replace_text(path, updated, newline=newline)


def _cited(ctx: JobContext, plan_rel: str) -> tuple:
    """``(sizing rel, baton rel)`` the plan's ``sizing_object`` and that sizing's ``baton`` name, each
    ``None`` when absent or not an existing file in its records home."""
    from coordinator_core.ops._path_guard import contained_path
    from coordinator_core.ops.dispatch_emit import register_gate
    from coordinator_core.ops.dispatch_emit.plan_row_coding import yaml_load
    from coordinator_core.session.record_homes import home_dir

    text = _read(ctx, plan_rel)
    cited = _plan_fm(text).get("sizing_object") if text is not None else None
    sizing_rel = register_gate.sizing_file_rel(ctx.root, cited) if isinstance(cited, str) and cited else None
    if sizing_rel is None:
        return None, None
    body = _read(ctx, sizing_rel)
    try:
        doc = yaml_load(body) if body is not None else None
    except Exception:  # noqa: BLE001
        doc = None
    baton = doc.get("baton") if isinstance(doc, dict) else None
    if not isinstance(baton, str) or not baton:
        return sizing_rel, None
    from coordinator_core.session.output_tree_layout import locate

    guarded = contained_path(ctx.root / locate(str(ctx.root), baton), [Path(home_dir(str(ctx.root), "handoffs"))])
    if guarded is None or not guarded.is_file():
        return sizing_rel, None
    return sizing_rel, guarded.relative_to(ctx.root.resolve()).as_posix()


def _write_resolution(ctx: JobContext, sizing_rel: str, sha: str) -> Optional[str]:
    """Write ``resolution: {sha, run_id}`` beside the shipped sizing's status; an error text or None."""
    from coordinator_core.frontmatter.primitives import write_fm_nested_field
    from coordinator_core.frontmatter.schema_validate import format_validation_errors, validate_frontmatter
    from coordinator_core.locked_write import MutateAbort, locked_rmw
    from coordinator_core.ops.dispatch_emit.plan_row_coding import yaml_load
    from coordinator_core.ops.dispatch_emit.register_gate import RESOLUTION_RUN_ID

    if not _RESOLUTION_SHA.match(sha or "") or not RESOLUTION_RUN_ID.match(ctx.run_id or ""):
        return f"unrecordable resolution sha={sha!r} run_id={ctx.run_id!r}"
    schema_path = Path(__file__).resolve().parents[2] / "frontmatter" / "schemas" / "sizing-object.schema.json"

    def mutate(old: str) -> str:
        new = write_fm_nested_field(old, "resolution", f'  sha: "{sha}"\n  run_id: "{ctx.run_id}"\n')
        errors = validate_frontmatter(yaml_load(new) or {}, schema_path)
        if errors:
            raise MutateAbort(f"resolution write refused: {format_validation_errors(errors)}")
        return new

    try:
        locked_rmw(ctx.root / sizing_rel, mutate, repo_root=ctx.root)
    except MutateAbort as exc:
        return str(exc.args[0]) if exc.args else "resolution write refused"
    except Exception as exc:  # noqa: BLE001 -- lock timeout, I/O
        return f"resolution write refused: {type(exc).__name__}"
    return None


def _record_resolution(ctx: JobContext, sizing_rel: str, sha: str) -> None:
    """Append the sizing's row to the local resolution ledger (never committed); failures are dropped."""
    import hashlib
    import json as _json
    from datetime import timezone

    from coordinator_core.atomic_append import append_line
    from coordinator_core.ops.dispatch_emit.plan_row_coding import yaml_load

    try:
        doc = yaml_load(_read(ctx, sizing_rel) or "") or {}
        estimate = doc.get("estimate") if isinstance(doc.get("estimate"), dict) else {}
        words = "\n\n".join(
            str(v.get("text")) for v in doc.get("pm_verbatims") or [] if isinstance(v, dict) and v.get("text")
        ) or str(doc.get("intent") or "")
        row = {
            "id": doc.get("deliverable_id") or Path(sizing_rel).stem,
            "tshirt": estimate.get("tshirt") or "?",
            "route": doc.get("route"),
            "ask_sha256": hashlib.sha256(words.encode("utf-8")).hexdigest(),
            "resolved_sha": sha,
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "sizing": sizing_rel,
        }
        sink = ctx.root / SIZING_LEDGER_REL
        sink.parent.mkdir(parents=True, exist_ok=True)
        append_line(sink, (_json.dumps(row, sort_keys=True) + "\n").encode("utf-8"))
    except Exception:  # noqa: BLE001 -- a local ledger row is a report, never a gate
        pass


def _ledger_met_rows(ctx: JobContext) -> list:
    """Judge rows for the register ids the passed requirements ledger judged met (``ledger_met`` is
    set only when the ledger passed with nothing open); an unmet row is absent, so it stays open."""
    inputs = _inputs(ctx)
    text = inputs.get("ledger_met")
    if not isinstance(text, str) or ":" not in text:
        return []
    judged = {str(i) for i in inputs.get("ledger_judged") or ()}
    ids = [i.strip() for i in text.split(":", 1)[1].split(",") if i.strip()]
    wired = _landed_wired_proof(ctx)
    rows = []
    for i in ids:
        if i not in judged:
            continue
        proof = wired.get(i)
        command = str(proof["command"]) if isinstance(proof, dict) and proof.get("command") else None
        if command:
            observed = str(proof.get("output") or proof.get("observed") or "").strip()
            rows.append({
                "id": i, "claim": "this-plan", "status": "met", "wired": True, "observed_ref": command,
                "command": command, "observed": observed or f"{i} re-ran green: {command}",
            })
        else:
            rows.append({
                "id": i, "claim": "this-plan", "status": "met", "wired": True, "observed_ref": "requirements ledger",
                "command": "requirements ledger", "observed": f"{i} judged met by the requirements ledger",
            })
    return rows


def _landed_wired_proof(ctx: JobContext) -> dict:
    """``{row id: {command, output}}`` from the run's landed marker ``met_by_wired``; ``{}`` when none reads."""
    try:
        from coordinator_core.ops.dispatch_emit import ask_contract, halted_run

        marker = halted_run._read(ask_contract.record_dir(ctx.root, ctx.run_id))
    except (OSError, ValueError):
        return {}
    proof = marker.get("met_by_wired") if isinstance(marker, dict) else None
    return proof if isinstance(proof, dict) else {}


def _sizing_held_incomplete(ctx: JobContext, plan_rel: str) -> bool:
    """True while a recorded incomplete row is still unlanded or open in the plan, or the plan is unreadable."""
    if not _inputs(ctx).get("incomplete"):
        return False
    if _inputs(ctx).get("unlanded"):
        return True
    text = _read(ctx, plan_rel)
    return text is None or bool(_incomplete_rows(ctx, plan_rel, text))


def _sizing_ship(ctx: JobContext) -> LegResult:
    """Write the judged register rows back onto the cited sizing, then ship it through ``sizing.ship``;
    an applied ship stamps the resolution and adds the ``Sizing-Shipped`` trailer to the close commit."""
    plan_rel, sha = _plan_rel(ctx), ctx.terminal_sha
    if not plan_rel or not sha:
        return _leg("not-applicable", "run has no plan or terminal commit")
    sizing_rel, _ = _cited(ctx, plan_rel)
    if sizing_rel is None:
        return _leg("not-applicable", "plan cites no sizing")
    if _not_opted_in(ctx):
        return _leg("not-applicable", _NOT_OPTED_IN)
    from coordinator_core.ops.dispatch_emit import register_gate
    from coordinator_core.warm.entry_seam import reentrant_dispatch

    notes: list = []
    criterion = _criterion(ctx)
    ledger_rows = _ledger_met_rows(ctx)
    if criterion and (
        withheld := _withheld_register_ids(criterion) | register_gate.withheld_register_rows(ctx.root, plan_rel, criterion)
    ):
        if ctx.withheld_wait:
            ledger_rows = [r for r in ledger_rows if r["id"] not in withheld]
        criterion = {
            **criterion,
            "register_rows": [
                r for r in (criterion.get("register_rows") or [])
                if isinstance(r, dict)
                and (r.get("id") not in withheld or (not ctx.withheld_wait and r.get("status") == "met"))
            ],
        }
    if ledger_rows:
        ledger_ids = {r["id"] for r in ledger_rows}
        # The ledger verdict is the one source for a row it judged met: the criterion's own verdict on that id is dropped from both writes.
        criterion = {
            **(criterion or {}),
            "register_rows": [
                r for r in ((criterion or {}).get("register_rows") or [])
                if not (isinstance(r, dict) and str(r.get("id")) in ledger_ids)
            ],
        }
        merged = {**criterion, "register_rows": [*criterion["register_rows"], *ledger_rows]}
        settled = register_gate.register_writeback(
            ctx.root, plan_rel, {"criterion": merged}, sha, also_claim=[r["id"] for r in ledger_rows]
        )
        if settled.get("register_sizing"):
            _note_written(ctx, settled["register_sizing"])
            notes.append("ledger-met register rows written")
        elif settled.get("register_writeback_error"):
            return _leg_full("failed", f"ledger-met rows: {settled['register_writeback_error']}", ctx)
    if not ctx.withheld_wait and _sizing_held_incomplete(ctx, plan_rel):
        return _leg_full(
            "ran" if notes else "not-applicable", "; ".join([*notes, "run incomplete: sizing stays live"]), ctx
        )
    wrote = register_gate.register_writeback(ctx.root, plan_rel, {"criterion": criterion} if criterion else None, sha)
    if wrote.get("register_sizing"):
        _note_written(ctx, wrote["register_sizing"])
        notes.append("register rows written")
    elif wrote.get("register_writeback_error"):
        notes.append(f"register write-back refused: {wrote['register_writeback_error']}")
    if ctx.withheld_wait:
        return _leg_full("queued", "; ".join([ctx.withheld_wait, *notes]), ctx)
    try:
        reply = reentrant_dispatch("sizing.ship", {"sizing_path": sizing_rel}, repo_root=ctx.common_dir)
    except Exception as exc:  # noqa: BLE001 -- recorded; the landing stands
        return _leg("failed", f"sizing.ship raised {type(exc).__name__}", ctx)
    if not isinstance(reply, dict) or reply.get("exit_code") != 0:
        refusal = reply.get("error") if isinstance(reply, dict) else reply
        return _leg_full("failed", "; ".join([*notes, f"ship skipped: {refusal}"]), ctx)
    if not reply.get("applied"):
        return _leg_full("ran", "; ".join([*notes, "sizing already shipped"]), ctx)
    error = _write_resolution(ctx, sizing_rel, sha)
    _note_written(ctx, sizing_rel)
    ctx.trailers.append(f"Sizing-Shipped: {sizing_rel} {sha}")
    _record_resolution(ctx, sizing_rel, sha)
    notes.append(f"sizing {sizing_rel} shipped" + (f"; resolution not written: {error}" if error else ""))
    return _leg_full("failed" if error else "ran", "; ".join(notes), ctx)


def _deliverable_cascade(ctx: JobContext) -> LegResult:
    """Advance the sizing and baton records the run's own plan names, via ``cascade_run`` -- never the corpus."""
    plan_rel, sha = _plan_rel(ctx), ctx.terminal_sha
    if not plan_rel or not sha:
        return _leg("not-applicable", "run has no plan or terminal commit")
    if _not_opted_in(ctx):
        return _leg("not-applicable", _NOT_OPTED_IN)
    text = _read(ctx, plan_rel)
    fm = _plan_fm(text) if text is not None else {}
    if fm.get("status") != "implemented":
        return _leg("not-applicable", "plan is not implemented")
    sizing_rel, baton_rel = _cited(ctx, plan_rel)
    rels = list(dict.fromkeys(
        r for r in (sizing_rel, baton_rel, *(Path(b).as_posix() for b in ctx.claimed_batons)) if r
    ))
    from coordinator_core.ops.dispatch_emit.plan_linked_handoffs import linked_handoffs

    rels = list(dict.fromkeys([*rels, *linked_handoffs(ctx.root, plan_rel)]))
    if not rels:
        return _leg("not-applicable", "run names no sizing or baton record")
    from coordinator_core.ops.deliverable_cascade import cascade_run

    did = fm.get("deliverable_id")
    session = ctx.record.get("session_id")
    reply = cascade_run(
        ctx.root, did.strip() if isinstance(did, str) else "", rels, sha,
        repo_root=ctx.common_dir, plan_path=plan_rel, caller_session_id=session if isinstance(session, str) else "",
    )
    _note_written(ctx, *reply.get("mutated_paths", ()))
    return _leg(
        "ran",
        f"cascade over {len(rels)} record(s): {len(reply['advanced'])} advanced, "
        f"{len(reply['already_advanced'])} already, {len(reply['refused'])} refused, "
        f"{len(reply['unreadable'])} unreadable",
        ctx,
    )


def _completion_entry(ctx: JobContext) -> LegResult:
    plan_rel = _plan_rel(ctx)
    if not plan_rel:
        return _leg("not-applicable", "run has no plan")
    if _not_opted_in(ctx):
        return _leg("not-applicable", _NOT_OPTED_IN)
    from coordinator_core.ops.dispatch_emit.run_close_completion import completion_entry_leg

    ledger_met = _inputs(ctx).get("ledger_met")
    result, written = completion_entry_leg(
        ctx.root, ctx.run_id, plan_rel, _criterion(ctx), ledger_met=ledger_met if isinstance(ledger_met, str) else None
    )
    if result.status in ("ran", "discharged"):
        _note_written(ctx, *written)
    return result


def _baton_ship(ctx: JobContext) -> LegResult:
    if not ctx.claimed_batons:
        return _leg("not-applicable", "run claims no baton")
    criterion = _criterion(ctx)
    status = criterion.get("status") if criterion else None
    ledger_met = _inputs(ctx).get("ledger_met")
    refuse = None
    if not ctx.terminal_sha:
        refuse = "no terminal commit to ship the batons at"
    elif not (status == "met" or run_close.ledger_discharges(status, ledger_met)):
        refuse = f"criterion {status or 'absent'}: batons not shipped"
    from coordinator_core.ops.dispatch_emit.run_close_baton_ship import ship_delivered

    result, shipped = ship_delivered(
        ctx.root, ctx.run_id, list(ctx.claimed_batons), ctx.terminal_sha or "", _plan_rel(ctx), refuse
    )
    _note_written(ctx, *shipped)
    return result


def _lessons(ctx: JobContext) -> LegResult:
    from coordinator_core.ops.dispatch_emit.run_close_lessons import lessons_leg

    return lessons_leg(ctx.root, ctx.run_id, _criterion(ctx))


def _run_closed_lines(ctx: JobContext) -> list:
    """``Checkpoint-Run-Closed`` lines for the run's bases when its terminal commit was a landing
    (not a halt, not a checkpoint) that does not already name them."""
    from coordinator_core.ops.dispatch_emit.checkpoint_stamp import (
        _HALT_SUBJECT_PREFIX,
        _LANDING_TRAILER_LINE,
        parse_checkpoint,
        run_closed_bases,
        run_closed_trailer_lines,
    )
    from coordinator_core.ops.dispatch_emit.landing_integrity import closing_bases

    message = (_meta(ctx, ctx.terminal_sha) or {}).get("message") or ""
    if message.startswith(_HALT_SUBJECT_PREFIX) or not _LANDING_TRAILER_LINE.search(message):
        return []
    if parse_checkpoint(message) is not None:
        return []
    closed = run_closed_bases(message)
    return run_closed_trailer_lines(b for b in closing_bases(ctx.root, ctx.run_id, ctx.record) if b not in closed)


def _record_usage(ctx: JobContext) -> str:
    """Record the run's figures (``run_record.record``) and write the ceremony-keyed spend row. Returns a
    note for the leg's detail when ``usage.json`` could carry no reason, else "". Never raises and never
    changes the leg's outcome."""
    try:
        from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
        from coordinator_core.usage import run_record, run_spend

        run_id = run_close.bare_run_id(ctx.run_id)
        sid = ctx.record.get("session_id")
        result = run_record.record(
            ctx.root, run_id, figures_as_of="close", session_ids=(sid,) if isinstance(sid, str) and sid else ())
        if result["scan"]:
            spent = run_spend.record_run("", str(ctx.root), run_id, "emit", scan=result["scan"])
            if spent.get("spend_row"):
                _note_written(ctx, spent["spend_row"])
        if not result["written"]:
            return result["reason"]
        _note_written(ctx, f"{RECORD_DIR_ROOT}/{run_id}/usage.json")
        return ""
    except Exception as exc:  # noqa: BLE001 - telemetry never fails the close
        return f"usage scan failed: {type(exc).__name__}"


def _status_of(data: bytes) -> str:
    from coordinator_core import plan_completion_ledger as ledger
    from coordinator_core.frontmatter.primitives import read_fm_field_unquoted

    text = data.replace(b"\r\n", b"\n").decode("utf-8", errors="replace")
    return read_fm_field_unquoted(ledger.frontmatter(text), "status") or ""


def _record_completion_row(ctx: JobContext, rel: str) -> str:
    """Append ``rel``'s ledger row when its disk status newly reads completed against HEAD; returns "" or
    why the row is missing."""
    from coordinator_core import plan_completion_ledger as ledger
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.git.git_state import head_blobs

    path = ctx.root / rel
    if not path.is_file():
        return ""
    data = path.read_bytes().replace(b"\r\n", b"\n")
    status = _status_of(data)
    if status not in ledger.COMPLETED_STATUSES:
        return ""
    at_head = head_blobs(ctx.root, [rel]).get(rel)
    if at_head is not None:
        found = read_object(ctx.common_dir, at_head[1])
        if found is None:
            return "its HEAD blob is unreadable"
        if _status_of(found[1]) == status:
            return ""
    if not ctx.terminal_sha:
        return "the run has no terminal commit"
    blob = ledger.blob_id(data)
    if not ledger.has_blob(ctx.root, blob):
        text = data.decode("utf-8", errors="replace")
        ledger.append_row(ctx.root, ledger.make_row(
            rel, status, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), ctx.terminal_sha,
            data, ledger.tshirt(ctx.root, ledger.frontmatter(text)), ledger.spine_writes(text),
        ))
    _note_written(ctx, ledger.LEDGER)
    return "" if ledger.has_blob(ctx.root, blob) else "the ledger append has not landed"


def _record_completions(ctx: JobContext) -> str:
    """One plan-completion row for each plan this close newly completed (the run's plan or a ``.md`` under
    ``docs/plans/``), noted for the close commit; returns "" or the reason a row is missing."""
    from coordinator_core.ops.dispatch_emit import process_artifact_policy

    if not process_artifact_policy.hosts_coordinator_state(ctx.root):
        return ""
    own = _plan_rel(ctx)
    missing = []
    for rel in [p for p in ctx.written if p.endswith(".md") and (p == own or p.startswith("docs/plans/"))]:
        try:
            why = _record_completion_row(ctx, rel)
        except Exception as exc:  # noqa: BLE001 -- one plan's row never blocks the others or the flip's commit
            why = f"{type(exc).__name__}: {exc}"
        if why:
            missing.append(f"{rel} ({why})")
    return "completion row missing: " + "; ".join(missing) if missing else ""


def _close_commit(ctx: JobContext) -> LegResult:
    """Record usage and plan completions, then land the legs' paths (``_land_close_commit``). A missing
    completion row fails the leg; a usage path that could write no ``usage.json`` is named in its detail."""
    note = _record_usage(ctx)
    missing = _record_completions(ctx)
    result = _land_close_commit(ctx)
    if missing:
        return _leg_full("failed", "; ".join(part for part in (missing, result.detail, note) if part), ctx)
    if not note:
        return result
    return _leg(result.status, "; ".join(part for part in (result.detail, note) if part), ctx)


def _land_close_commit(ctx: JobContext) -> LegResult:
    """Land exactly the paths the legs wrote in one Form 4 commit, never a peer's dirty file. A lost
    compare-and-swap re-seeds from the new HEAD (``CLOSE_COMMIT_CAS_RETRIES`` times), then the leg fails
    naming the paths still dirty."""
    from coordinator_core.ops.dispatch_emit import process_artifact_policy

    if not process_artifact_policy.hosts_coordinator_state(ctx.root):
        process_artifact_policy.exclude_locally(ctx.root, ctx.written)
        return _leg("not-applicable", "repo not opted into coordinator state")
    paths = list(dict.fromkeys(ctx.written))
    if not paths:
        return _leg("not-applicable", "no leg wrote a tracked path")
    from functools import partial

    from coordinator_core import plan_completion_ledger as ledger
    from coordinator_core.git.commit import (
        CommitRefused,
        FilterUnsupported,
        NothingToCommit,
        commit_paths,
        hash_worktree_blobs_via_spawn,
    )
    from coordinator_core.git.commit_trailers import apply_missing_trailers
    from coordinator_core.git.index_write import IndexStaleAfterCommit, IndexWriteError
    from coordinator_core.ops.dispatch_emit.worktree_snapshot import worktree_snapshot

    snapshot = worktree_snapshot(ctx.root, paths, [], [])
    if snapshot is not None:
        ignored = set(snapshot.ignored_among(paths))
        paths = [p for p in paths if p in snapshot.changed and p not in ignored]
    if not paths:
        return _leg("ran", "no written path differs from HEAD")
    message = f"close: {len(paths)} path(s) for run {ctx.run_id}"
    trailers = [*ctx.trailers, *_run_closed_lines(ctx)]
    if trailers:
        message += "\n\n" + "\n".join(trailers)
    message = apply_missing_trailers(message, ctx.root, paths)
    reason = ""
    for _attempt in range(CLOSE_COMMIT_CAS_RETRIES + 1):
        try:
            outcome = commit_paths(
                ctx.root, paths, message, prefer_deliberate_stage=True,
                blob_fallback=partial(hash_worktree_blobs_via_spawn, cwd=ctx.root),
            )
        except NothingToCommit:
            return _leg("ran", "nothing differs from HEAD")
        except IndexStaleAfterCommit:
            return _leg("ran", f"{len(paths)} path(s) landed; index stale")
        except (FilterUnsupported, IndexWriteError) as exc:
            reason = str(exc)
            break
        except CommitRefused as exc:
            reason = str(exc)
            if "compare-and-swap failed" not in reason:
                break
            continue
        if ledger.LEDGER in outcome.staged_preferred:
            return _leg("failed", f"{ledger.LEDGER}: the staged copy was committed at {outcome.sha[:10]}, "
                        "not this close's rows", ctx)
        return _leg("ran", f"{len(paths)} path(s) landed at {outcome.sha[:10]}")
    return _leg("failed", f"close commit not landed; still dirty: {', '.join(paths)} ({reason})", ctx)


def _launch_close_review(ctx: JobContext) -> bool:
    """Detach ``close_review.py`` for this run; False when the spawn failed."""
    from coordinator_core.ops.ceremony.detached_spawn import spawn_detached

    engine = Path(__file__).resolve().parents[3]
    params = json.dumps({"claimed_batons": list(ctx.claimed_batons)})
    return spawn_detached(
        str(engine), str(Path(__file__).with_name("close_review.py")),
        [ctx.run_id, "--root", str(ctx.root), "--params", params],
    )


def _post_close(ctx: JobContext) -> LegResult:
    """Flag structural-index staleness (never refresh), fire the scip launcher and the
    detached ``close.review`` job, then run ``baton-chain-closure`` for the claimed
    batons and record its outcome."""
    from coordinator_core.ops.ceremony import post_close_admission as admission

    launched: list[str] = []
    deferred: list[str] = []
    problems: list[str] = []
    avail_mb, trusted = admission.read_available()
    admitted_mb = 0
    flag_note = ""
    try:
        flag_note = _bin_script("structural-index-refresh").flag_staleness(ctx.root) or ""
    except Exception as exc:  # a flag read never stops the launchers
        problems.append(f"structural-index-flag {type(exc).__name__}")
    for label, call in (
        ("scip-rebuild", lambda: _bin_script("scip-rebuild-at-ceremony").run(_CEREMONY_NAME, ctx.root)),
    ):
        verdict = admission.admit(label, avail_mb, trusted, admitted_mb)
        if not verdict.admitted:
            deferred.append(f"{label} ({verdict.reason})")
            continue
        try:
            call()
            launched.append(label)
            admitted_mb += admission.DECLARED_PEAK_MB[label]
            admission.notice(verdict, ctx.run_id)
        except Exception as exc:  # one launcher's failure never stops the other
            problems.append(f"{label} {type(exc).__name__}")
    try:
        if _queued_legs(ctx.root, ctx.run_id, ("review",)):
            if _launch_close_review(ctx):
                launched.append("close.review")
            else:
                problems.append("close.review not started")
    except Exception as exc:  # the review leg then reads failed at the deadline
        problems.append(f"close.review {type(exc).__name__}")
    chain_note = _chain_closure_note(ctx, problems)
    reap_note = _reap_note(ctx, problems)
    detail = f"launched: {', '.join(launched) or 'none'}"
    if flag_note:
        detail += f"; {flag_note}"
    if deferred:
        detail += f"; deferred: {', '.join(deferred)}"
    detail += f"; {chain_note}; {reap_note}"
    if problems:
        detail += f"; failed: {', '.join(problems)}"
    return LegResult("failed" if problems else "ran", run_close.scrub_detail(detail))


def _reap_note(ctx: JobContext, problems: list[str]) -> str:
    """Run the abandoned-run reaper in-process, last; a raise or ``ok: false`` is appended to
    ``problems`` as ``reap <reason>`` and never stops the leg. Trap: the leg carries no session id, so
    the reaper's peer-claim withhold does not run here."""
    try:
        from coordinator_core.ops.dispatch_emit import abandoned_runs

        reply = abandoned_runs._handler({}, repo_root=ctx.root)
    except Exception as exc:
        problems.append(f"reap {type(exc).__name__}")
        return "reaped: not run"
    if not isinstance(reply, dict) or not reply.get("ok"):
        reason = reply.get("error", "not ok") if isinstance(reply, dict) else "bad reply"
        problems.append(f"reap {reason}")
        return "reaped: not run"
    reaped = reply.get("reaped") or []
    return f"reaped: {len(reaped)} run(s)"


def _chain_closure_note(ctx: JobContext, problems: list[str]) -> str:
    """Run ``chain_verdicts`` for the claimed batons; a raise is appended to ``problems``."""
    if not ctx.claimed_batons:
        return "chain-closure: run claims no baton"
    try:
        verdicts = _bin_script("baton-chain-closure").chain_verdicts(ctx.root, list(ctx.claimed_batons))
    except Exception as exc:  # the launchers already ran; the leg is recorded failed
        problems.append(f"baton-chain-closure {type(exc).__name__}")
        return "chain-closure: not run"
    closed = sorted({v.chain for v in verdicts if v.closed and v.chain})
    note = f"chain-closure: {len(verdicts)} baton(s), {len(closed)} chain(s) closed"
    return f"{note}: {', '.join(closed)}" if closed else note


def _symbol_knowledge(ctx: JobContext) -> LegResult:
    from coordinator_core.symbol_knowledge.leg import symbol_knowledge_leg

    return symbol_knowledge_leg(ctx)


_RUN_ID_SHAPE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _resume_run_id(ctx: JobContext) -> Optional[str]:
    """The halted predecessor a refire resumes: ``record["resume"]["run_id"]`` (halt_refire.RESUME_KEYS)
    or the ``resume_run_id`` close input. ``resume_halt_sha`` is a commit sha and is never read here."""
    resume = ctx.record.get("resume")
    named = resume.get("run_id") if isinstance(resume, dict) else _inputs(ctx).get("resume_run_id")
    if isinstance(named, str) and named != ctx.run_id and _RUN_ID_SHAPE.fullmatch(named) and ".." not in named:
        return named
    return None


def _scratch_reap(ctx: JobContext) -> LegResult:
    """Tombstone the run's ledgered scratch, and the halted predecessor's when this run resumed one."""
    from coordinator_core.ops.dispatch_emit import run_scratch, run_scratch_reap
    from coordinator_core.ops.records_off_switch import hold_text

    paused = hold_text(ctx.root)
    ids = [ctx.run_id]
    predecessor = _resume_run_id(ctx)
    if predecessor:
        ids.append(predecessor)
    removed = kept = refused = 0
    held: list[str] = []
    seen = False
    for rid in ids:
        owns = (
            os.path.lexists(run_scratch.ledger_path(ctx.root, rid))
            or os.path.lexists(ctx.root / "scratch" / "warp" / rid)
        )
        if not owns:
            continue
        seen = True
        if paused:
            continue
        reply = run_scratch_reap.reap_run(ctx.root, rid)
        removed += len(reply["removed"])
        kept += len(reply["kept"])
        refused += len(reply["refused"])
        if reply["held"]:
            held.append(rid)
    swept, sweep_error = _sweep_run_scratch_roots()
    if not seen and not swept and not sweep_error:
        return LegResult("not-applicable", "no scratch ledger or warp dir for the run")
    detail = f"scratch-reap: removed {removed}, kept {kept}, refused {refused}, run-scratch swept {swept}"
    if held:
        detail += f"; held: {', '.join(held)}"
    if seen and paused:
        detail += f"; {paused}"
    if sweep_error:
        detail += f"; run-scratch sweep failed: {sweep_error}"
    return _leg("ran", detail, ctx)


def _sweep_run_scratch_roots() -> tuple[int, str]:
    """Claims `run_scratch.sweep` removed under the scratch and build roots (dead owner, excess keep)."""
    from coordinator_core import run_scratch
    from coordinator_core.ops.deletion_journal import trigger_scope

    try:
        with trigger_scope("close-background"):
            return len(run_scratch.sweep_boxes()), ""
    except Exception as exc:  # noqa: BLE001
        return 0, f"{type(exc).__name__}: {exc}"


def _clean_clone_proof(ctx: JobContext) -> LegResult:
    """Spawn the clean-clone runner detached for the terminal sha; never waits for it."""
    if not ctx.terminal_sha:
        return LegResult("not-applicable", "no terminal commit")
    import subprocess

    from coordinator_core.ops.ceremony.detached_spawn import _child_env, _windows_detached_flags
    from coordinator_core.ops.clean_clone_proof_contract import RUNNER_MODULE

    from coordinator_core.bash_guards._heavy_command_class import admit_before_spawn

    admission = admit_before_spawn("clean-clone-proof-launch", 0.25)
    if not admission.admitted:
        return _leg("failed", f"clean-clone spawn not admitted: {admission.reason}", ctx)
    kwargs: dict = {"creationflags": _windows_detached_flags()} if sys.platform == "win32" else {"start_new_session": True}
    engine = str(Path(__file__).resolve().parents[3])
    try:
        subprocess.Popen(
            [sys.executable, "-P", "-m", RUNNER_MODULE, "--repo", str(ctx.root), "--run-id", ctx.run_id],
            cwd=str(ctx.root),
            env=_child_env(engine),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=kwargs.pop("creationflags", getattr(subprocess, "CREATE_NO_WINDOW", 0)),
            **kwargs,
        )
    except Exception as exc:  # noqa: BLE001 -- a spawn failure is this leg's failure, not the job's
        return _failed("clean-clone spawn: ", exc)
    return LegResult("ran", "clean-clone proof spawned")


DEFAULT_RUNNERS: Mapping[str, Runner] = {
    "review-stamp": _review_stamp,
    "coded-stamp": _coded_stamp,
    "sizing-ship": _sizing_ship,
    "plan-reconciliation": _plan_flip,
    "deliverable-cascade": _deliverable_cascade,
    "completion-entry": _completion_entry,
    "baton-ship": _baton_ship,
    "lessons": _lessons,
    "close-commit": _close_commit,
    "clean-clone-proof": _clean_clone_proof,
    "baton-drain": _baton_drain,
    "orientation-refresh": _orientation_refresh,
    "memo-lifecycle": _memo_lifecycle,
    "post-close": _post_close,
    "symbol-knowledge": _symbol_knowledge,
    "scratch-reap": _scratch_reap,
}


def _now_for(deadline_text: str) -> datetime:
    aware = datetime.now().astimezone()
    try:
        return aware if aware.tzinfo and datetime.fromisoformat(deadline_text).tzinfo else datetime.now()
    except ValueError:
        return aware


def _load_record(root: Path, run_id: str) -> Any:
    try:
        return json.loads((root / run_close.close_job_path(run_id)).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FileNotFoundError(run_close.close_job_path(run_id)) from exc


def _queued_legs(
    root: Path, run_id: str, legs: Sequence[str] = BACKGROUND_LEGS, record: Any = None
) -> list[str]:
    """Legs the record still lists ``queued`` and whose deadline has not passed, in ledger order.

    ``record`` is the already-parsed close-job record; omitted, it is read here."""
    if record is None:
        record = _load_record(root, run_id)
    resolved = run_close.read_close_job(root, run_id, _now_for(str(record.get("deadline", ""))))
    return [leg for leg in legs if leg in resolved and resolved[leg].status == "queued"]


def _sizing_unshipped(ctx: JobContext) -> bool:
    """True when the plan cites a sizing whose on-disk ``status`` is still ``sized`` or ``routed``."""
    plan_rel = _plan_rel(ctx)
    if not plan_rel or not ctx.terminal_sha or _sizing_held_incomplete(ctx, plan_rel):
        return False
    from coordinator_core.frontmatter.primitives import read_fm_field_unquoted

    sizing_rel, _ = _cited(ctx, plan_rel)
    text = _read(ctx, sizing_rel) if sizing_rel else None
    return text is not None and read_fm_field_unquoted(text, "status") in ("sized", "routed")


def _waiting_legs(legs: Mapping[str, Any]) -> set[str]:
    return {
        leg for leg, value in (legs or {}).items()
        if leg in _WHOLE_PLAN_LEGS and isinstance(value, dict)
        and str(value.get("detail", "")).startswith(_PARTIAL_CLOSE)
    }


def _legs_owed(ctx: JobContext, record: Any) -> list[str]:
    """The queued legs, held whole-plan legs, and the close commit for their writes."""
    owed = set(_queued_legs(ctx.root, ctx.run_id, record=record))
    legs = record.get("legs") if isinstance(record, dict) else None
    waiting = _waiting_legs(legs)
    if waiting and not ctx.withheld_wait:
        if "close-commit" in legs:
            owed.add("close-commit")
        if waiting - owed:
            from coordinator_core.ops.dispatch_emit.land_run import _CLOSE_JOB_WINDOW_MINUTES

            # A dependency may outlive the original job window. Re-arm the ordinary
            # continuation and review queue as soon as the dependency is satisfied.
            deadline = datetime.now().astimezone() + timedelta(minutes=_CLOSE_JOB_WINDOW_MINUTES)
            run_close.amend_close_job(ctx.root, ctx.run_id, queue=waiting, deadline=deadline)
    owed.update(waiting)
    entry = legs.get("sizing-ship") if isinstance(legs, dict) else None
    if (
        isinstance(entry, dict)
        and entry.get("status") in ("not-applicable", "failed")
        and _sizing_unshipped(ctx)
    ):
        owed.update(("sizing-ship", "close-commit"))
    return [leg for leg in BACKGROUND_LEGS if leg in owed]


def _no_legs_cause(root: Path, run_id: str) -> str:
    """Why a record that exists owes nothing: each leg's recorded status, as one line."""
    record = _load_record(root, run_id)
    legs = record.get("legs") if isinstance(record, dict) else None
    if not isinstance(legs, dict) or not legs:
        return "close-job record lists no legs"
    statuses = ", ".join(
        f"{leg}={entry.get('status') if isinstance(entry, dict) else '?'}" for leg, entry in legs.items()
    )
    return f"no leg is queued and no sizing-ship is owed (cited sizing shipped or none cited): {statuses}"


def _owner_ids(clauses: list) -> set[str]:
    return {
        rid for clause in clauses if isinstance(clause, dict) and isinstance(clause.get("rows"), list)
        for rid in clause["rows"] if isinstance(rid, str) and rid
    }


def _waiter_path(root: Path, plan: str) -> Path:
    import hashlib

    key = hashlib.sha256(plan.encode("utf-8")).hexdigest()
    return root / run_close.close_job_path(f"withheld/{key}")


def _run_name(value: object) -> bool:
    return isinstance(value, str) and bool(_RUN_ID_SHAPE.fullmatch(value)) and ".." not in value


def _waiters(path: Path, plan: str) -> tuple[list[dict], list[dict]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [], []
    runs = data.get("runs") if isinstance(data, dict) else None
    if not isinstance(runs, list) or data.get("plan") != plan:
        raise ValueError("wrong plan or missing runs")
    for entry in runs:
        if not (
            isinstance(entry, dict) and _run_name(entry.get("id"))
            and isinstance(entry.get("sha"), str) and _FULL_SHA.fullmatch(entry["sha"])
            and isinstance(entry.get("rows"), list) and all(isinstance(r, str) for r in entry["rows"])
        ):
            raise ValueError("invalid waiting run")
    pending = data.get("pending", [])
    if not isinstance(pending, list) or not all(
        isinstance(job, dict) and _run_name(job.get("source")) and _run_name(job.get("payer"))
        and (job.get("resume") is None or _run_name(job["resume"]))
        and isinstance(job.get("rows"), list) and all(isinstance(r, str) for r in job["rows"])
        for job in pending
    ):
        raise ValueError("invalid pending wake")
    return runs, pending


def _write_waiters(path: Path, plan: str, runs: list[dict], pending: list[dict]) -> None:
    if runs:
        run_close._write_atomic(path, {"plan": plan, "runs": runs, "pending": pending})
    else:
        path.unlink(missing_ok=True)


def _waiter(ctx: JobContext) -> dict:
    clauses = (_criterion(ctx) or {}).get("withheld_clauses") or []
    rows = _owner_ids(clauses if isinstance(clauses, list) else [clauses])
    return {"id": ctx.run_id, "sha": ctx.terminal_sha, "rows": sorted(rows)}


def _index_wait(ctx: JobContext, plan: str, waiting: bool) -> bool:
    from coordinator_core.locked_write import held_lock

    path = _waiter_path(ctx.root, plan)
    with held_lock(path, timeout=0.1, holder_label="partial close"):
        prior, pending = _waiters(path, plan)
        runs = [i for i in prior if i["id"] != ctx.run_id or (not waiting and i["sha"] != ctx.terminal_sha)]
        if waiting:
            entry = _waiter(ctx)
            if not entry["rows"] or not _run_name(ctx.run_id) or not _FULL_SHA.fullmatch(ctx.terminal_sha or ""):
                return False
            if entry in prior:
                return True
            runs.append(entry)
        if runs != prior:
            _write_waiters(path, plan, runs, pending)
    return waiting


def _catch_up_waiter(ctx: JobContext, plan: str) -> None:
    """A landing can commit and finish its scan before this run registers."""
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.git.git_state import head_sha

    oid = _blob(ctx, head_sha(ctx.root, fresh=True), plan)
    found = read_object(ctx.common_dir, oid) if isinstance(oid, str) else None
    if not found or found[0] != "blob" or _withheld_wait(ctx, source=found[1].decode("utf-8")):
        return
    if not _launch_continuation(ctx, wake={plan: _waiter(ctx)["rows"]}, resume=ctx.run_id):
        _LOG.warning("Waiting close %s needs re-close", ctx.run_id)


def _schedule_waiters(ctx: JobContext) -> None:
    matches = {}
    for plan, flipped in ctx.coded.items():
        try:
            runs, _ = _waiters(_waiter_path(ctx.root, plan), plan)
        except (ValueError, OSError) as exc:
            _LOG.warning("Waiting closes for %s are unreadable (%s)", plan, type(exc).__name__)
            continue
        if not runs:
            _LOG.debug("No waiting closes for %s", plan)
        rows = flipped.intersection(r for run in runs if run["id"] != ctx.run_id for r in run["rows"])
        if rows:
            matches[plan] = sorted(rows)
    if matches and not _launch_continuation(ctx, wake=matches):
        _LOG.warning("Waiting closes after %s need re-close", ctx.run_id)


@dataclass(frozen=True)
class _Wake:
    plan: str
    entry: dict
    origin: str
    payer: str
    continuation: bool


def _wake_ready(ctx: JobContext, wake: _Wake) -> bool:
    """The lookup only locates a close job. Its current verdict and the live plan decide."""
    if (
        _plan_rel(ctx) != wake.plan or ctx.record.get("run_id") != ctx.run_id
        or ctx.withheld_wait or _waiter(ctx) != wake.entry
        or (_criterion(ctx) or {}).get("status") != "met" or ctx.record.get("falsifier_broken") is not None
        or _inputs(ctx).get("unlanded")
    ):
        return False
    legs = ctx.record["legs"]
    if not _waiting_legs(legs) and not (wake.continuation and any(_deferrals(ctx.record, leg) for leg in legs)):
        return False
    text = _read(ctx, wake.plan)
    if not text or _incomplete_rows(ctx, wake.plan, text):
        return False
    latest = run_close._load(ctx.root, wake.origin)
    if not latest or latest.get("run_id") != wake.origin:
        return False
    if latest.get("plan_rel") == wake.plan and (
        latest.get("falsifier_broken") is not None
        or (latest.get("criterion") or {}).get("status") in {"not_met", "indeterminate"}
    ):
        return False
    records = [ctx.record]
    if latest.get("plan_rel") == wake.plan:
        records.append(latest)
    for record in records:
        if (_close_engine_run(record) or {}).get("status") not in ("pass", "not_possible", "not_applicable"):
            return False
    receipt = _inputs(ctx).get("review_record")
    if receipt:
        from coordinator_core.ops.review_stamp import _load_sidecar

        data = _load_sidecar(ctx.root / receipt)
        if not data or (data.get("criterion") or {}).get("status") != "met":
            return False
    stamp = _plan_fm(text).get("review_stamp") or {}
    return not stamp.get("criterion") or stamp["criterion"].get("status") == "met"


def _paid_legs(ctx: JobContext, plan: str, payer: str) -> set[str]:
    """Share only confirmed payments for this implemented plan. A different baton is still owed."""
    if payer == ctx.run_id or not _run_name(payer):
        return set()
    record = run_close._load(ctx.root, payer)
    if (not record or record.get("run_id") != payer or record.get("plan_rel") != plan
            or (record.get("criterion") or {}).get("status") != "met" or record.get("falsifier_broken") is not None):
        return set()
    legs = record["legs"]
    if any(legs.get(k, {}).get("status") != "ran" for k in ("plan-reconciliation", "close-commit")):
        return set()
    fm = _plan_fm(_read(ctx, plan) or "")
    stamp = fm.get("review_stamp") or {}
    if (fm.get("status") != "implemented" or (stamp.get("criterion") or {}).get("status") != "met"
            or not record.get("terminal_sha") or stamp.get("terminal_commit_sha") != record["terminal_sha"]):
        return set()
    shared = {"review-stamp", "plan-reconciliation", "sizing-ship", "deliverable-cascade", "completion-entry"}
    if ctx.claimed_batons and set(ctx.claimed_batons) <= set(record.get("claimed_batons") or ()):
        from coordinator_core.ops.dispatch_emit.run_close_baton_ship import _has_ledger_row, _stamped

        sha = record["terminal_sha"]
        if all((body := _read(ctx, path)) and _stamped(body, sha) and _has_ledger_row(body, payer, sha)
               for path in ctx.claimed_batons):
            shared.add("baton-ship")
    return {k for k in shared if legs.get(k, {}).get("status") in ("ran", "discharged")}


def _wake_plan(origin: JobContext, plan: str, request: dict, started: float) -> None:
    from contextlib import ExitStack

    from coordinator_core.locked_write import LockTimeout, held_lock

    path = _waiter_path(origin.root, plan)

    def index_lock():
        return held_lock(path, timeout=0.1, holder_label="wake lookup")

    with ExitStack() as active:
        with index_lock():
            runs, pending = _waiters(path, plan)
            if not runs:
                return
            try:
                active.enter_context(held_lock(path.with_suffix(".wake"), timeout=0, holder_label="wake closes"))
            except LockTimeout:
                if request not in pending:
                    _write_waiters(path, plan, runs, [*pending, request])
                return

        last_payer = ""
        while True:
            source = request["source"]
            paid_by = last_payer if last_payer and _paid_legs(origin, plan, last_payer) else request["payer"]
            catch_up = request.get("resume") == source
            for entry in runs:
                rid = entry["id"]
                if catch_up != (rid == source) or not set(request["rows"]).intersection(entry["rows"]):
                    continue
                ctx = JobContext(origin.root, origin.common_dir, rid, (), None)
                wake = _Wake(plan, entry, source, paid_by, request.get("resume") == rid)

                handed_off = False

                def again(job: JobContext) -> bool:
                    nonlocal handed_off
                    handed_off = True
                    # A continuation takes over this plan, including any queued landings.
                    active.close()
                    return _launch_continuation(
                        replace(origin, run_id=source), wake={plan: request["rows"]}, payer=paid_by, resume=job.run_id,
                    )

                left = JOB_BUDGET_MS - (time.process_time() - started) * 1000
                try:
                    outcome = run_and_continue(ctx, launch=again, wake=wake, budget_ms=max(left, 0.0))
                except (OSError, ValueError, TypeError) as exc:
                    _LOG.warning("Waiting close %s unreadable (%s)", rid, type(exc).__name__)
                    continue
                if handed_off:
                    return
                if outcome and _paid_legs(origin, plan, rid):
                    last_payer = paid_by = rid
            with index_lock():
                runs, pending = _waiters(path, plan)
                if not pending:
                    # A new landing must see either an owner that will drain it or a free lock.
                    active.close()
                    return
                request = pending.pop(0)
                _write_waiters(path, plan, runs, pending)


def _wake_waiters(origin: JobContext, plans: dict, payer: str, resume: Optional[str]) -> None:
    started = time.process_time()
    for plan, flipped in plans.items():
        request = {"source": origin.run_id, "rows": flipped, "payer": payer, "resume": resume}
        try:
            _wake_plan(origin, plan, request, started)
        except Exception as exc:  # a re-close can still pay the original legs
            _LOG.warning("Could not resume waiting closes for %s (%s)", plan, type(exc).__name__)


def run_background(
    ctx: JobContext,
    runners: Optional[Mapping[str, Runner]] = None,
    budget_ms: float = JOB_BUDGET_MS,
    cpu_ms: Callable[[], float] = lambda: time.process_time() * 1000.0,
    wake: Optional[_Wake] = None,
) -> dict[str, LegResult]:
    """Pay each owed background leg (``_legs_owed``) in ledger order and record its outcome.

    Raises FileNotFoundError when the run has no close-job record. Returns leg -> outcome.
    """
    table = DEFAULT_RUNNERS if runners is None else runners
    started = cpu_ms()
    outcomes: dict[str, LegResult] = {}
    record = _load_record(ctx.root, ctx.run_id)
    ctx = replace(ctx, record=record if isinstance(record, dict) else {})
    if not ctx.claimed_batons:
        claimed = ctx.record.get("claimed_batons")
        if isinstance(claimed, list):
            ctx = replace(ctx, claimed_batons=tuple(b for b in claimed if isinstance(b, str)))
    if ctx.terminal_sha is None:
        sha = record.get("terminal_sha") if isinstance(record, dict) else None
        if isinstance(sha, str) and sha:
            ctx = replace(ctx, terminal_sha=sha)
    ctx = replace(ctx, withheld_wait=_withheld_wait(ctx), coded={})
    paid = set()
    if wake:
        if not _wake_ready(ctx, wake):
            return {}
        paid = _paid_legs(ctx, wake.plan, wake.payer)
    ran_any = False
    deferred: list[str] = []
    for leg in _legs_owed(ctx, record):
        spent = cpu_ms() - started
        if wake and leg in paid:
            result = LegResult("discharged", f"paid by {wake.payer}")
        elif ctx.withheld_wait and leg in _WHOLE_PLAN_LEGS and leg != "sizing-ship":
            result = _leg_full("queued", ctx.withheld_wait, ctx)
        elif leg not in UNBUDGETED_LEGS and spent >= budget_ms:
            reason = f"job process time {spent:.0f}ms reached {budget_ms:.0f}ms"
            count = _deferrals(record, leg) + 1
            if count >= MAX_STALLED_DEFERRALS and not ran_any:
                result = LegResult("failed", f"not started: {reason}; deferred {count}x with no progress")
            else:
                result = LegResult("queued", f"{_DEFER_TAG}{count}: {reason}")
                deferred.append(leg)
        else:
            try:
                result = table[leg](ctx)
                if ctx.withheld_wait and leg == "sizing-ship" and result.status == "not-applicable":
                    result = _leg_full("queued", ctx.withheld_wait, ctx)
            except Exception as exc:  # a raising leg is recorded; the others still run
                result = _failed("", exc)
            ran_any = True
        outcomes[leg] = result
        run_close.record_leg_outcome(ctx.root, ctx.run_id, leg, result.status, result.detail)
    commit = outcomes.get("close-commit")
    if deferred and commit is not None and commit.status != "queued" and any(
        BACKGROUND_LEGS.index(d) < BACKGROUND_LEGS.index("close-commit") for d in deferred if d in BACKGROUND_LEGS
    ):
        again = LegResult("queued", f"{_DEFER_TAG}1: lands the deferred legs' writes")
        run_close.record_leg_outcome(ctx.root, ctx.run_id, "close-commit", again.status, again.detail)
    _settle_unqueued_review(ctx, outcomes.get("review-stamp"))
    _release_landed_claims(ctx)
    plan = _plan_rel(ctx)
    if plan and ctx.terminal_sha and ((_criterion(ctx) or {}).get("withheld_clauses")
                                      or _waiting_legs(ctx.record.get("legs") or {})):
        held = any((r.detail or "").startswith(_PARTIAL_CLOSE) for r in outcomes.values())
        if held or (outcomes and not deferred):
            try:
                if _index_wait(ctx, plan, held) and not deferred:
                    _catch_up_waiter(ctx, plan)
            except Exception as exc:
                _LOG.warning("Waiting close lookup for %s unavailable (%s)", plan, type(exc).__name__)
    if ctx.coded and commit and commit.status == "ran":
        try:
            _schedule_waiters(ctx)
        except Exception as exc:
            _LOG.warning("Waiting closes after %s need re-close (%s)", ctx.run_id, type(exc).__name__)
    return outcomes


def _settle_unqueued_review(ctx: JobContext, stamp: Optional[LegResult]) -> None:
    """The landing reply names ``review`` queued; when the ``review-stamp`` leg settled without queueing it,
    nothing would ever pay or time it out. Record it ``not-applicable`` with the stamp leg's reason."""
    if stamp is None or stamp.status == "queued":
        return
    try:
        record = _load_record(ctx.root, ctx.run_id)
        if "review" in (record.get("legs") or {}):
            return
        deadline = datetime.fromisoformat(str(record.get("deadline", "")))
        run_close.amend_close_job(ctx.root, ctx.run_id, queue=("review",), deadline=deadline)
        reason = stamp.detail or f"review-stamp {stamp.status}"
        run_close.record_leg_outcome(
            ctx.root, ctx.run_id, "review", "not-applicable", run_close.scrub_detail(f"review did not run: {reason}", ctx.root)
        )
    except Exception as exc:  # noqa: BLE001 -- the stamp leg's own outcome stands
        try:
            run_close.record_leg_outcome(
                ctx.root, ctx.run_id, "review", "failed", run_close.scrub_detail(f"review settle failed: {exc}", ctx.root)
            )
        except Exception:  # noqa: BLE001 -- no record to write to
            pass


def _deferrals(record: Any, leg: str) -> int:
    entry = record.get("legs", {}).get(leg) if isinstance(record, dict) else None
    match = re.match(rf"{_DEFER_TAG}(\d+):", str(entry.get("detail", ""))) if isinstance(entry, dict) else None
    return int(match.group(1)) if match else 0


def _launch_continuation(ctx: JobContext, **extra: Any) -> bool:
    """Detach one continuation for deferred legs or newly delivered dependencies."""
    from coordinator_core.ops.ceremony.detached_spawn import spawn_detached

    engine = Path(__file__).resolve().parents[3]
    params = json.dumps({"claimed_batons": list(ctx.claimed_batons), "source_memo": ctx.source_memo, **extra})
    return spawn_detached(
        str(engine), str(Path(__file__).resolve()), [ctx.run_id, "--root", str(ctx.root), "--params", params]
    )


def run_and_continue(
    ctx: JobContext, launch: Callable[[JobContext], bool] = _launch_continuation, **kwargs: Any
) -> dict[str, LegResult]:
    """``run_background``, then one detached continuation when it deferred legs after making progress.

    trap: a leg whose own detached job is running also answers ``queued`` (``symbol-knowledge``); only a
    budget deferral is continued, or each continuation would start that job again."""
    outcomes = run_background(ctx, **kwargs)
    deferred = [
        leg for leg, r in outcomes.items() if r.status == "queued" and str(r.detail or "").startswith(_DEFER_TAG)
    ]
    progressed = any(r.status != "queued" for r in outcomes.values())
    if deferred and progressed and not launch(ctx):
        for leg in deferred:
            reason = "continuation job did not start"
            run_close.record_leg_outcome(ctx.root, ctx.run_id, leg, "failed", reason)
            outcomes[leg] = LegResult("failed", reason)
    return outcomes


def _release_landed_claims(ctx: JobContext) -> None:
    """One in-process release of the landing session's claims on the paths the landing carried;
    a failure retains the claims and never touches a leg outcome."""
    record = ctx.record
    sid = record.get("session_id")
    landed = _inputs(ctx).get("landed_paths")
    if not isinstance(sid, str) or not isinstance(landed, list):
        return
    from coordinator_core.session.scope import release_committed_claims_in_process_or_retain

    release_committed_claims_in_process_or_retain(ctx.root, [p for p in landed if isinstance(p, str)], sid, "close_background")


def _context(root: Path, common_dir: Path, params: Mapping[str, Any]) -> JobContext:
    run_id = params.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        raise ValueError("run_id is required")
    batons = params.get("claimed_batons") or []
    if not isinstance(batons, (list, tuple)) or not all(isinstance(b, str) for b in batons):
        raise ValueError("claimed_batons must be a list of repo-relative paths")
    memo = params.get("source_memo")
    if memo is not None and not isinstance(memo, str):
        raise ValueError("source_memo must be a string")
    return JobContext(root, common_dir, run_id, tuple(batons), memo or None)


def _summary(run_id: str, outcomes: Mapping[str, LegResult]) -> dict[str, Any]:
    summary = {"run_id": run_id, "legs": {leg: r.to_dict() for leg, r in outcomes.items()}}
    if any(r.status == "queued" and r.detail.startswith(_PARTIAL_CLOSE) for r in outcomes.values()):
        summary["outcome"] = "partial"
    return summary


@register_op("close.background")
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "close.background": pay the run's queued background legs.

    Params: run_id (str), claimed_batons (list of repo-relative paths), source_memo (str|null).
    repo_root: the git common dir injected by dispatch. Returns ``{run_id, legs}`` telemetry;
    the caller never acts on it (FIRE_AND_FORGET). A malformed request or a missing close-job
    record returns ``{"error": ...}``.
    """
    from coordinator_core.lifecycle import main_worktree_root

    if repo_root is None:
        return {"error": "close.background requires a repo root"}
    try:
        ctx = _context(main_worktree_root(Path(repo_root)), Path(repo_root), params or {})
        outcomes = run_and_continue(ctx)
        if not outcomes:
            cause = _no_legs_cause(ctx.root, ctx.run_id)
            return {"error": run_close.scrub_detail(f"no legs paid for run {ctx.run_id}: {cause}")}
        return _summary(ctx.run_id, outcomes)
    except (ValueError, FileNotFoundError) as exc:
        return {"error": run_close.scrub_detail(f"{type(exc).__name__}: {exc}")}


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Entry for ``spawn_detached``: ``close_background.py <run_id> --root DIR --params JSON``."""
    parser = argparse.ArgumentParser(description="close.background job")
    parser.add_argument("run_id")
    parser.add_argument("--root", required=True)
    parser.add_argument("--params", default="{}", help="JSON: claimed_batons, source_memo")
    args = parser.parse_args(argv)
    from coordinator_core.git.git_dir import resolve_git_common_dir

    from coordinator_core.ops import engine_children

    root = Path(args.root)
    prior_owner = os.environ.get(engine_children.OWNER_ENV)
    owner = engine_children.adopt_self_as_owner()
    try:
        params = {**json.loads(args.params), "run_id": args.run_id}
        ctx = _context(root, resolve_git_common_dir(root), params)
        if "wake" in params:
            _wake_waiters(ctx, params["wake"], params.get("payer", ctx.run_id), params.get("resume"))
        else:
            run_and_continue(ctx)
    except (ValueError, FileNotFoundError) as exc:
        print(run_close.scrub_detail(f"close.background: {type(exc).__name__}: {exc}"), file=sys.stderr)
        return 1
    finally:
        engine_children.reap_owner(owner)
        if prior_owner is None:
            os.environ.pop(engine_children.OWNER_ENV, None)
        else:
            os.environ[engine_children.OWNER_ENV] = prior_owner
    return 0


if __name__ == "__main__":
    sys.exit(main())
